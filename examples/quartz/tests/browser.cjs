const {chromium} = require('playwright-core');
const {resolve} = require('node:path');
const {pathToFileURL} = require('node:url');
const assert = require('node:assert/strict');

async function run() {
  const browser = await chromium.launch();
  try {
    for (const width of [1280, 390]) {
      const page = await browser.newPage({viewport:{width, height:width === 390 ? 844 : 720}});
      const errors = [];
      page.on('pageerror', e => errors.push(e.message));
      page.on('request', r => {if (!r.url().startsWith('file:')) errors.push('External request')});
      page.setDefaultTimeout(4000);
      const at = Date.UTC(2026,0,1);
      const day = 86400000;
      await page.clock.setFixedTime(at);
      await page.goto(pathToFileURL(resolve(__dirname, '../demo.html')).href);
      await page.locator('#begin').waitFor();
      const reload = async () => {
        await page.reload();
        await page.locator('#begin').waitFor();
      };
      const button = selector => page.locator(selector).click();
      const content = () => page.locator('body').innerText();
      const fits = async () => assert.ok(await page.evaluate(() =>
        document.documentElement.scrollWidth <= innerWidth), 'Horizontal overflow');
      await fits();
      if (width > 800) assert.ok(await page.locator('#begin').evaluate(el =>
        el.getBoundingClientRect().bottom <= innerHeight), 'Start button below fold');
      await button('summary');
      assert.match(await content(), /Git supplied both numbers/);
      assert.match(await content(), /Memory · previous value · unverified/);
      assert.doesNotMatch(await content(), /Harbor|delivery logs/);
      await button('#begin');
      await page.locator('#minutes').waitFor();
      await fits();
      assert.doesNotMatch(await content(), /30 minutes/);
      await button('#check button[type="submit"]');
      assert.ok(await page.locator('#minutes').isVisible());

      async function answer(input, action, recall, outcome, expected, hint = false) {
        if (hint) { await button('#hint'); await page.locator('#reference').waitFor(); }
        if (input === null) await button('#forgot');
        else {
          await page.fill('#minutes', input);
          await page.press('#minutes', 'Enter');
        }
        await page.locator('#wait').waitFor();
        await fits();
        await button('#' + action);
        await page.locator('#again').waitFor();
        await fits();
        assert.equal(await page.locator('aside .status').first().innerText(), recall);
        assert.ok((await page.locator('h1').innerText()).startsWith(outcome));
        assert.deepEqual(await page.locator('tbody tr:first-child td').allTextContents(), ['1 receipt','2 receipts']);
        await reload();
        assert.match(await content(), expected);
        assert.doesNotMatch(await content(), /30 minutes|retry_minutes/);
      }

      await answer('15','wait','Missed','One receipt',/1 recall attempt · 1 missed · Box 0/);
      await button('#begin');
      await answer('30','wait','Practice','One receipt',/2 recall attempts · 1 missed · Box 0/);
      await button('#attempts summary');
      assert.deepEqual(await page.locator('#attempts time').count(), 2);
      await page.clock.setFixedTime(at+day-1);
      await reload();
      assert.equal(await page.locator('#begin').innerText(), 'Practice again');
      await page.clock.setFixedTime(at+day);
      await reload();
      assert.equal(await page.locator('#begin').innerText(), 'Start delayed check');
      await button('#begin');
      const historyBefore = await page.evaluate(() => JSON.stringify(localStorage));
      await button('#skip');
      await page.locator('#begin').waitFor();
      assert.equal(await page.evaluate(() => JSON.stringify(localStorage)), historyBefore);
      assert.equal(await page.locator('#begin').innerText(), 'Start delayed check');
      assert.doesNotMatch(await content(), /30 minutes|retry_minutes/);
      await button('#begin');
      await answer('30','replay','Delayed recall','Two receipts',/3 recall attempts · 2 missed · Box 0/);
      await page.clock.setFixedTime(at+day*2);
      await reload();
      await button('#begin');
      await answer('30','wait','Assisted','One receipt',/Box 0/, true);
      await button('#begin');
      await answer(null,'hold','Missed','No receipt',/Box 0/);
      await button('#begin');
      await answer('30','cancel','Practice','No receipt',/Box 0/);
      await page.clock.setFixedTime(at+day*3);
      await reload();
      await button('#source');
      await page.locator('pre').waitFor();
      await reload();
      assert.equal(await page.locator('#begin').innerText(), 'Practice again');
      await button('#begin');
      await page.fill('#minutes','15');
      await page.press('#minutes','Enter');
      await page.locator('#wait').waitFor();
      await reload();
      assert.match(await content(), /7 recall attempts · 6 missed/);
      await page.evaluate(() => localStorage.setItem('unrelated', 'kept'));
      await button('#reset');
      await page.locator('pre').waitFor();
      assert.equal(await page.evaluate(() => localStorage.getItem('unrelated')), 'kept');
      assert.match(await content(), /Start practice/);
      assert.doesNotMatch(await content(), /7 recall/);
      assert.deepEqual(errors, []);
      console.log('PASS',width,'px, simulated dates, all four actions, reload, reset, no external requests');
      await page.close();
    }
  } finally { await browser.close(); }
}
run().catch(err => {console.error(err); process.exitCode = 1;});
