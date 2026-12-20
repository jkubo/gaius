const {chromium} = require('playwright-core');
const assert = require('node:assert/strict');
const {resolve} = require('node:path');
const {pathToFileURL} = require('node:url');

const demo = pathToFileURL(resolve(__dirname,'../demo.html')).href;
const at = Date.UTC(2026,0,1);
const day = 86400000;

async function main() {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext();
    const errors = [];
    context.on('request', req => { if (req.url() !== demo) errors.push('external request'); });
    context.on('page', page => page.on('pageerror', err => errors.push(err.message)));
    context.setDefaultTimeout(5000);
    const [a,b] = await Promise.all([context.newPage(),context.newPage()]);
    async function open(page, time) {
      await page.clock.setFixedTime(time);
      await page.goto(demo);
      await page.locator('#begin').waitFor();
    }
    const begin = async page => {
      await page.click('#begin');
      await page.waitForSelector('#minutes');
    };
    const answer = async page => {
      await page.fill('#minutes','30');
      await page.press('#minutes','Enter');
      await page.waitForSelector('#wait');
    };
    const choose = async (page,id) => {
      await page.click('#'+id);
      await page.waitForSelector('#again');
    };
    const log = page => page.evaluate(()=>JSON.parse(localStorage.getItem('gaius.practice.v3.example/quartz')).events);
    await open(a,at);
    await begin(a);
    await answer(a);
    await choose(a,'wait');

    await open(a,at+day);
    await begin(a);
    await open(b,at+day);
    await b.click('#source');
    await b.waitForSelector('pre');
    const before = await log(b);
    assert.equal(before.at(-1).kind,'source');
    await answer(a);
    await choose(a,'wait');
    const after = await log(a);
    assert.deepEqual(after.slice(0,before.length),before);
    assert.equal(after.at(-2).result,'practice');
    assert.match(await a.innerText('#attempts summary'),/2 recall attempts · 0 missed · Box 0/);
    console.log('PASS another tab exposed the answer, both tabs retained all events, no delayed credit');

    await open(a,at+day*2);
    await begin(a);
    await answer(a);
    await open(b,at+day*2);
    assert.match(await b.innerText('#attempts summary'),/Box 0/);
    await choose(a,'replay');
    assert.match(await a.innerText('#attempts summary'),/1 missed · Box 0/);
    console.log('PASS no promotion before the incident or after a wrong action');

    await open(a,at+day*3);
    await begin(a);
    await answer(a);
    await choose(a,'wait');
    assert.match(await a.innerText('#attempts summary'),/1 missed · Box 1/);

    await Promise.all([open(a,at+day*4),open(b,at+day*4)]);
    await Promise.all([begin(a),begin(b)]);
    await Promise.all([answer(a),answer(b)]);
    await Promise.all([choose(a,'wait'),choose(b,'wait')]);
    const shared = await log(b);
    assert.equal(shared.filter(e=>e.kind==='recall').length,6);
    assert.equal(shared.filter(e=>e.kind==='decision').length,6);
    assert.equal(shared.filter(e=>e.kind==='recall' && e.at===at+day*4 && e.result==='delayed').length,1);
    await open(a,at+day*4);
    assert.match(await a.innerText('#attempts summary'),/6 recall attempts · 1 missed · Box 1/);
    console.log('PASS simultaneous submissions kept both attempts, overlapping decisions earned no extra credit');

    await begin(a);
    await b.click('#reset');
    await b.waitForSelector('pre');
    await a.fill('#minutes','30');
    await a.press('#minutes','Enter');
    await a.waitForSelector('#begin');
    assert.deepEqual((await log(a)).map(e=>e.kind),['source']);
    console.log('PASS a stale tab cannot restore a reset history');
    assert.deepEqual(errors,[]);
  } finally { await browser.close(); }
}
main().catch(e=>{console.error(e);process.exitCode=1;});
