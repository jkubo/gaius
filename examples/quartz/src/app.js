'use strict';
const $ = id => document.getElementById(id);
const data = JSON.parse($('course').textContent);
const {before, now, incident} = data;
const model = practiceModel(data);
const key = 'gaius.practice.v3.' + data.id;
const labels = ['Change', 'Recall', 'Incident', 'Debrief'];
const captions = {practice:'Practice', delayed:'Delayed recall', assisted:'Assisted', missed:'Missed'};
const escapeText = text => String(text).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
const dateText = at => new Date(at).toLocaleString(undefined, {dateStyle:'medium', timeStyle:'short'});
let answer, hint, attempt, started, events = [], generation, busy = false;
let persistent = Boolean(navigator.locks && crypto.randomUUID);
const stale = new Error('This demo was reset in another tab.');
function act(fn) {
  return async () => {
    if (busy) return;
    busy = true;
    try { await fn(); }
    catch (error) {
      if (error !== stale) throw error;
      location.reload();
    } finally { busy = false; }
  };
}
// Re-read, grade and append under the same origin-wide lock. A stale tab
// cannot overwrite another tab's reveal, earn duplicate credit or undo a reset.
async function update(makeEvent, reset = false) {
  if (persistent) {
    try {
      return await navigator.locks.request(key, () => {
        const state = reset ? null : JSON.parse(localStorage.getItem(key) || 'null');
        if (!reset && generation && state?.generation !== generation) throw stale;
        if (state && (!Array.isArray(state.events) || typeof state.generation !== 'string'
          || !state.events.every(e => e && Number.isSafeInteger(e.at) && e.at >= 0
            && typeof e.policy === 'string' && (e.kind === 'source'
              || (e.kind === 'recall' && Object.hasOwn(captions,e.result))
              || (e.kind === 'decision' && typeof e.correct === 'boolean'))))) throw Error('History');
        const current = state || {generation:crypto.randomUUID(), events:[]};
        const event = makeEvent(current.events);
        if (event) {
          current.events.push(event);
          localStorage.setItem(key, JSON.stringify(current));
        }
        generation = current.generation;
        events = current.events;
        $('storage').textContent = 'Progress stays in this browser';
        return event;
      });
    } catch (error) {
      if (error === stale) throw error;
      persistent = false;
    }
  }
  $('storage').textContent = 'Temporary session · storage unavailable';
  if (reset) events = [];
  const event = makeEvent(events);
  if (event) events.push(event);
  return event;
}
function historyPanel(p) {
  if (!p.checks.length) return '';
  const log = p.checks.slice().reverse().map(e =>
    `<div class="row"><time>${dateText(e.at)}</time><span>${captions[e.result]} · ${e.decision === undefined ? 'Unfinished' : e.decision ? 'Correct action' : 'Wrong action'}</span></div>`).join('');
  return `<details id="attempts"><summary>${p.checks.length} recall attempt${p.checks.length === 1 ? '' : 's'} · ${p.misses} missed · Box ${p.box}</summary>${log}</details>`;
}
function page(step, title, intro, content) {
  $('steps').innerHTML = labels.map((label, i) =>
    `<li class="${i < step ? 'done' : i === step ? 'active' : ''}" ${i === step ? 'aria-current="step"' : ''}>
      <b>${i < step ? '✓' : i+1}</b>${label}</li>`).join('');
  $('view').innerHTML = `<div class="eyebrow">Quartz &nbsp;/&nbsp; Email delivery &nbsp;·&nbsp; ${now.revision}</div>
    <h1 tabindex="-1" id="headline">${title}</h1>
    <p class="lead">${intro}</p><div class="layout">${content}</div>`;
  $('headline').focus({preventScroll:true});
  window.scrollTo(0,0);
}
function row(label, status, ok) {
  return `<div class="row"><span>${label}</span><span class="status ${ok ? '' : 'warn'}">${status}</span></div>`;
}
function evidence() {
  return `<details><summary>Inspect Gaius evidence</summary>
    <p>Gaius compared <code>quartz.json</code> in two Git commits, <code>${data.base}</code> and <code>${data.head}</code>. Git supplied both numbers.</p>
    <p>${data.candidate ? 'A local note mentions the earlier retry window. That makes this a question to revisit.' : 'No earlier value was flagged for review.'}</p>
    ${data.notes.map(n => `<p>Memory · ${escapeText(n.mentions)} value · ${escapeText(n.verification)}${n.conflict ? ' · disputed' : ''}</p>`).join('')}
    <p>This synthetic example has no snapshot of a running worker. The delivery rules are simulated.</p></details>`;
}
async function change(show = false, reset = false) {
  answer = null;
  hint = false;
  const reveal = await update(log => show || model.progress(log, Date.now()).dueAt === null
    ? model.exposure(Date.now()) : null, reset);
  const p = model.progress(events, Date.now());
  if (reveal) {
    page(0, 'Your retry policy changed.',
      'In this simulation, an agent updated the email worker. Review the change before your next call.',
      `<section class="panel">
        <div class="code">
          <div class="bar"><span class="source">Retry policy</span><span>${before.revision} → ${now.revision}</span></div>
          <pre aria-label="Configuration changes"><span>  {</span><span class="minus">−   "retry_minutes": ${before.retry_minutes},</span><span class="plus">+   "retry_minutes": ${now.retry_minutes},</span><span>    "manual_replay": "new_job"</span><span>  }</span></pre>
        </div>
        <div class="pad">
          <div class="caption">Decision note · Git commit</div>
          <p>${escapeText(data.reason)}</p>
          ${evidence()}
        </div>
      </section>
      <aside class="panel pad">
        <div class="caption">Policy comparison</div>
        ${row('Retry window', 'Changed', false)}
        ${row('Replay behavior', 'Unchanged', true)}
        <div class="rule"></div>
        <h2>Two quick checks</h2>
        <p class="small">Recall the new window, then handle an incident. You just saw the answer, so this round counts as practice.</p>
        <button id="begin" class="primary">Start practice</button>
        ${historyPanel(p)}
      </aside>`);
  } else {
    const due = p.due ? 'Ready now' : dateText(p.dueAt);
    page(0, p.due ? 'Time for a delayed check.' : 'Your next recall check.',
      'The answer stays hidden. Try the policy and incident again, or inspect the change.',
      `<section class="panel pad"><div class="caption">Quartz · Current policy</div>
        ${row('Latest recall', captions[p.lastCheck?.result] || 'No attempts', p.lastCheck?.result === 'delayed')}
        ${p.decision !== undefined ? row('Last incident', p.decision ? 'Correct' : 'Missed', p.decision) : ''}
        ${historyPanel(p)}
      </section>
      <aside class="panel pad">
        <div class="caption">Next delayed check</div><h2 id="due">${due}</h2>
        <p class="small">Viewing the answer or practicing restarts the wait. To advance, recall the policy and choose the right action on a delayed check.</p>
        <button id="begin" class="primary">${p.due ? 'Start delayed check' : 'Practice again'}</button>
        <button id="source" class="hint">Review change and restart the wait</button>
      </aside>`);
    $('source').onclick = act(() => change(true));
  }
  $('begin').onclick = act(async () => {
    await update(() => reveal ? model.exposure(Date.now()) : null);
    recall();
  });
}
function recall() {
  started = Date.now();
  const due = model.progress(events, started).due;
  page(1, 'How long will Quartz retry?',
    'A failed delivery moves to manual review when its retry window ends. Enter the current window from memory.',
    `<form class="panel pad" id="check">
      <h2><label for="minutes">Retry window</label></h2>
      <div class="formline"><input id="minutes" type="text" inputmode="numeric" pattern="[0-9]{1,3}" maxlength="3" required autocomplete="off" aria-describedby="unit"><span id="unit">minutes</span></div>
      <button class="primary" type="submit">Lock in answer</button>
      <button id="forgot" type="button" class="hint">I don’t remember (record a miss)</button>
      <button id="skip" type="button" class="hint">Skip without grading</button>
    </form>
    <aside class="panel pad"><div class="caption">${due ? 'Delayed check' : 'Practice'}</div>
      <p>Your answer is recorded when you submit. You’ll see the result after the incident.</p>
      <p class="small">Opening the source marks this attempt as assisted.</p>
      <button id="hint" type="button" class="hint">Show current policy</button>
      <p id="reference" role="status" hidden></p>
    </aside>`);
  $('hint').onclick = act(async () => {
    hint = true;
    await update(() => model.exposure(Date.now()));
    $('reference').hidden = false;
    $('reference').textContent = `Assisted · ${now.revision} allows ${now.retry_minutes} minutes.`;
    $('hint').hidden = true;
    $('minutes').focus({preventScroll:true});
  });
  $('forgot').onclick = act(scenario);
  $('skip').onclick = act(() => change());
  $('check').onsubmit = event => {
    event.preventDefault();
    return act(() => {
      answer = Number($('minutes').value);
      return scenario();
    })();
  };
  $('minutes').focus({preventScroll:true});
}
async function scenario() {
  attempt = await update(log => model.recall(log, answer, hint, Date.now(), started));
  page(2, data.card.q,
    `A receipt is ${incident.age} minutes late. Deliver it once at the first opportunity. Choose one action.`,
    `<section class="panel">
      <div class="code">
        <div class="bar"><span class="source">worker.log</span><span>job 408</span></div>
        <div class="log">
          <p><b>09:00</b>Receipt queued</p>
          <p><b>09:05</b>Provider unavailable</p>
          <p><b>09:${incident.age}</b>Delivery still pending</p>
          <p><b>09:${incident.next_retry}</b><strong>Next worker tick</strong></p>
        </div>
      </div>
      <div class="pad"><div class="caption">Worker behavior</div>
        <p>A replay creates a separate job. The worker attempts every eligible job at its next tick. A paused job waits for a human. The provider accepts each delivery independently.</p>
      </div>
    </section>
    <aside class="panel pad"><h2>Choose an action</h2>
      <p class="small">This is a local simulation.</p>
      ${data.card.choices.map((c,i) => `<button class="choice" id="${c.id}"><b>${'ABCD'[i]}</b>${escapeText(c.t)}</button>`).join('')}
    </aside>`);
  for (const choice of data.card.choices) $(choice.id).onclick = act(() => finish(choice));
}
function comparison(action, chosen) {
  const labels = {wait:'Wait', replay:'Replay', hold:'Pause', cancel:'Cancel'};
  const [oldCount, newCount] = model.compare(action);
  const receipts = n => n === 1 ? '1 receipt' : n + ' receipts';
  return `<tr class="${action === chosen ? 'chosen' : ''}"><th scope="row">${labels[action]}</th><td>${receipts(oldCount)}</td><td>${receipts(newCount)}</td></tr>`;
}
async function finish(choice) {
  const action = choice.id;
  const result = await update(() => model.decide(attempt, action, Date.now()));
  const p = model.progress(events, Date.now());
  const title = ['No receipt delivered.', 'One receipt delivered.', 'Two receipts delivered.'][model.compare(action)[1]];
  const response = answer === null ? 'You marked the recall as a miss.' : `You entered ${answer} min.`;
  const message = result.correct ? 'Waiting delivered exactly once. Delayed credit requires both the policy and the action.'
    : 'The original job was still eligible. Waiting for its next attempt would have delivered once.';
  page(3, title, message,
    `<section class="panel pad">
      <div class="caption">Simulated outcome · 09:${incident.next_retry}</div>
      <p>The provider recovered at 09:${incident.recovery}. At the next tick, the original job was ${incident.next_retry} minutes old, inside the ${now.retry_minutes}-minute window. ${escapeText(choice.why)}</p>
      <table>
        <caption>Same incident, different policies</caption>
        <thead><tr><th scope="col">Action</th><th scope="col">${before.revision} · ${before.retry_minutes} min</th><th scope="col">${now.revision} · ${now.retry_minutes} min</th></tr></thead>
        <tbody>${data.card.choices.map(c => comparison(c.id, action)).join('')}</tbody>
      </table>
      <p>${model.compare('wait')[0] ? 'Both policies keep the original job active.' : 'At the next tick the old policy would have stopped retrying. The new policy keeps the original job active.'}</p>
      ${evidence()}
    </section>
    <aside class="panel pad">
      <div class="caption">This attempt</div>
      ${row('Recall', captions[attempt.result], attempt.result==='delayed')}
      ${row('Incident choice', result.correct ? 'Correct' : 'Missed', result.correct)}
      <p class="small">${response} The current window is ${now.retry_minutes} min.</p>
      ${historyPanel(p)}
      <p class="small">Next delayed check · ${dateText(p.dueAt)}</p>
      <button id="again" class="primary">View progress</button>
    </aside>`);
  $('again').onclick = act(async () => {await update(() => model.exposure(Date.now())); await change();});
}
$('reset').onclick = act(() => change(true, true));
act(() => change())();
