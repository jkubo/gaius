const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const practiceModel = require('../src/model.js');
const page = fs.readFileSync(path.resolve(__dirname,'../demo.html'),'utf8');
const course = JSON.parse(page.match(/<script type="application\/json" id="course">(.*?)<\/script>/s)[1]);
const m = practiceModel(course);
const day=86400000;
function submit(log, at, value, action, assisted = false) {
  const check = m.recall(log,value,assisted,at);
  log.push(check);
  if (action) log.push(m.decide(check,action,at));
  return m.progress(log,at);
}
test('the incident has an action that changes across revisions',()=>{
  assert.deepEqual(m.compare('replay'), [1,2]);
  assert.deepEqual(m.compare('wait'), [0,1]);
  assert.deepEqual(m.compare('cancel'), [0,0]);
  assert.deepEqual(m.compare('hold'), [0,0]);
});
test('a correct guess or instant retry cannot erase a miss',()=>{
  const log=[m.exposure(1)];
  submit(log,2,15,'wait');
  const p=submit(log,3,30,'wait');
  assert.equal(p.box,0);
  assert.equal(p.misses,1);
  assert.equal(p.checks.length,2);
  assert.equal(p.lastCheck.result,'practice');
});
test('delayed credit needs both answers and an uninterrupted attempt',()=>{
  const log=[m.exposure(0)];
  assert.equal(submit(log,day,30,'wait').box,1);
  assert.equal(submit(log,2*day,30,'replay').box,0);
  assert.equal(submit(log,3*day,30).box,0);
  const attempt=log.at(-1);
  log.push(m.exposure(3*day+1),m.decide(attempt,'wait',3*day+2));
  assert.equal(m.progress(log,4*day).box,0);
  assert.equal(submit(log,5*day,30,'wait',true).box,0);
});
test('the delay starts after the latest exposure and increases with the box',()=>{
  const log=[m.exposure(0)];
  assert.equal(submit(log,day-1,30,'wait').box,0);
  assert.equal(submit(log,2*day,30,'wait').box,1);
  const p=submit(log,3*day,30,'wait');
  assert.equal(p.box,2);
  assert.equal(p.dueAt,5*day);
  assert.equal(submit(log,4*day,30,'wait').box,2);
  assert.equal(submit(log,6*day,null,'wait').box,0);
});
test('an answer or incident edit cannot inherit a passing result',()=>{
  const log=[m.exposure(0)];
  assert.equal(submit(log,day,30,'wait').box,1);
  for(const variant of [
    {...course,now:{...course.now,retry_minutes:31}},
    {...course,incident:{...course.incident,next_retry:26}}]){
    assert.equal(practiceModel(variant).progress(log,day).box,0);
  }
  assert.equal(practiceModel({...course,reason:'different phrasing'}).progress(log,day).box,1);
});
