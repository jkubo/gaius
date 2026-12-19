// The Python grader supplies the box transitions. The waits belong to this example.
function practiceModel(course) {
  const {before, now, incident, boxes, counts, card} = course;
  const policy = JSON.stringify([before.retry_minutes, now.retry_minutes, now.manual_replay,
    incident.age, incident.recovery, incident.next_retry, card.choices.filter(c=>c.ok).map(c=>c.id)]);
  const day = 86400000;

  function progress(events, at) {
    let box = 0, last = null, previous;
    const checks = new Map();
    for (const event of events) {
      if (event.policy !== policy) continue;
      last = Math.max(last ?? 0, event.at);
      if (event.kind === 'recall') {
        checks.set(event.id, {...event});
        if (['missed','assisted'].includes(event.result)) box = boxes[box].miss;
      }
      if (event.kind === 'decision') {
        const check = checks.get(event.id);
        if (check && check.decision === undefined) {
          check.decision = event.correct;
          check.advanced = event.correct && check.result === 'delayed'
            && previous?.kind === 'recall' && previous.id === check.id;
          if (!event.correct) box = boxes[box].miss;
          else if (check.advanced) box = boxes[box].pass;
        }
      }
      previous = event;
    }
    const dueAt = last === null ? null : last + day * 2 ** Math.max(0, box - 1);
    const attempts = Array.from(checks.values());
    const lastCheck = attempts.at(-1);
    return {box, checks:attempts, decision:lastCheck?.decision, lastCheck, dueAt,
      due:dueAt !== null && at >= dueAt,
      misses:attempts.filter(e => ['missed','assisted'].includes(e.result) || e.decision === false).length};
  }

  function exposure(at) { return {kind:'source', at, policy}; }
  function recall(events, value, hint, at, started = at) {
    const result = value !== now.retry_minutes ? 'missed'
      : hint ? 'assisted' : progress(events, Math.min(started, at)).due ? 'delayed' : 'practice';
    return {kind:'recall', id:events.length, at, policy, result};
  }
  function decide(attempt, action, at) {
    const choice = card.choices.find(c => c.id === action);
    if (!choice) throw Error('Unknown action');
    return {kind:'decision', id:attempt.id, at, policy, correct:choice.ok};
  }
  function compare(action) { return counts.map(values => values[action]); }
  return {policy, progress, exposure, recall, decide, compare};
}
if (typeof module !== 'undefined') module.exports = practiceModel;
