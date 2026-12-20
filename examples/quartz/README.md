# Quartz

Open [demo.html](demo.html) locally. Try entering 15 minutes and replaying
the receipt. The simulated worker processes both pending jobs when the
provider recovers. Reset demo clears only this example's history.

## Evidence

[The builder](build_demo.py) commits the two versions from
[revisions.json](fixtures/revisions.json) in a temporary repository.
It imports [synthetic notes](fixtures/history.json) using Gaius in a
disposable home. Gaius detects the changed retry window from Git and finds
the matching earlier mention. There is no current-policy note. Removing
the earlier mention changes the review signal and leaves the committed
values intact. Raw note text stays out of the generated page.

This is one authored exercise. The decision changes because the original
job is still eligible at the next worker tick and replay creates another
job. The scenario assumes the provider accepts each delivery independently.
The CLI also works on other supported Git configurations.

## Grading

The page uses the public Gaius card validator and Leitner transitions.
Its local schedule starts after a day. Skip without grading returns to
the summary without recording an attempt. Viewing the policy still restarts
the wait. Choosing “I don’t remember” records a miss. A miss, assisted answer or
wrong action resets the box. Both a delayed recall and the matching correct
action are required for promotion. An interrupted check saves recall and
earns no promotion. Overlapping attempts cannot claim the same promotion.
Changing a policy value, incident timing or correct action starts a new history.

A browser with Web Locks and local storage can serialize submissions across
tabs sharing the same storage area. A reveal in a second tab restarts the
wait. If storage or locking is unavailable, practice stays in the current
page. Browser clocks and storage are under the learner's control.

## Verify

From this directory, with Git, Python 3.11 or newer, PyYAML and Node.js 22
or newer installed, run

```sh
python3 -I build_demo.py
python3 -m unittest discover -s tests
node --test tests/model.test.cjs
```

For optional Chromium checks, install the test dependency in a temporary
directory. The tests use simulated time and local file URLs.

```sh
deps="$(mktemp -d)"
npm install --prefix "$deps" --no-save --no-package-lock playwright-core@1.59.1
"$deps/node_modules/.bin/playwright-core" install chromium
NODE_PATH="$deps/node_modules" node tests/browser.cjs
NODE_PATH="$deps/node_modules" node tests/tabs.cjs
```
