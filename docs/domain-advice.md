# Reviewing domain coverage

`gaius domains` looks for repeated topics in broad domains and compares
recent prompt-hook emissions with the mix of facts in the local corpus.
It opens both databases read-only and needs no model or external service.
Running it never creates a domain, moves a fact or changes a ranking weight.

```sh
gaius domains
gaius domains --json
gaius domains --hours 48 --json
```

The JSON report uses schema `gaius.domains.v1`. Its two independent lists are
`branches` and `rebalance`. A missing facts database gives
`status=facts_unavailable`. A missing telemetry database leaves the topic
analysis available with `exposure.status=unavailable`.

## Topic suggestions

A domain such as `general` may contain separate clusters of DNS, testing
and backup knowledge. Within a specialist domain such as `networking`,
only related topics such as DNS, ingress or routing qualify. The advisor
prefers an existing matching domain, then an existing broader parent. For
example, if a DNS cluster appears in `general` and `networking` already
holds eligible facts, `route_existing` recommends reviewing that route.
A `branch` recommendation identifies a candidate new topic.

The advisor uses a fixed vocabulary. It skips rejected, tombstoned,
unresolved, failed, training-excluded and credential-bearing rows. An
inference needs a dated successful check. Repeated descriptions within
one domain count once after normalizing word sequences. The normalizer
ignores case, formatting, bare numbers and many address and path tokens.
Descriptions of different versions can collapse together. This is a
conservative estimate of topic support.

A statement contributes to a theme only when at least two distinct terms
match and a single theme has the most matches. The first recorded session
supplies its origin. Unknown origins and synthetic ingest names cannot
support a theme. Repetitions in later sessions add no support.

| Check | Minimum evidence |
|---|---|
| Source size | 40 distinct eligible statements |
| Theme size | 10 distinct statements spanning at least three vocabulary terms |
| Origins | Five sessions, with no one session contributing more than 40% |
| Remaining source after a new branch | 10 statements |

Each source gets up to three suggestions, ordered by distinct origin
sessions and then statement count. The report gives both counts and the
largest session's share. This measures repeated subject matter. Accuracy
requires separate verification.

### Extending the vocabulary

Local configuration in `~/.gaius/config.yaml` can map additional domain names
to existing categories and add up to 64 literal words per theme. For example,
this configuration maps a local domain to networking and adds DNS vocabulary.

```yaml
domain_advice:
  aliases:
    connectivity: networking
  theme_keywords:
    dns: [forwarder, delegation, authoritative]
```

Use lowercase words. The supported labels and their parent categories are in
`gaius/domain_advice.py`. The report emits only predefined labels and counts.
It omits aliases, local keywords, record identifiers, session identities,
hostnames and fact text. `corpus.unmapped` counts records from unrecognized
domains. Those records stay out of the comparison.

## Search coverage

The default window is seven days. Longer requested windows still use at most
seven days of available retrieval traces. Traces may cover less time due to
retention limits. A usable observation requires a successful
`UserPromptSubmit` hook with a linked retrieval trace. Its output must be
unclipped, with positive and equal selected and inline lengths. An injection
selection alone cannot establish that a hook emitted a fact. Hook output
also cannot establish that the model read or used it.

The advisor requires at least 20 prompts with eligible linked facts from
five recipient sessions and 50 distinct session–statement pairs. At least
80% of full prompt deliveries must have usable traces. At least 80% of
selected slots must map to eligible facts and a known recipient session.
Below those thresholds the status is `insufficient` and the report omits
rebalancing suggestions.

Within each session a repeated statement counts once. The advisor averages
domain shares across sessions with equal session weights. It compares these
shares with each domain's fraction of distinct eligible statements. Only
domains with at least ten statements qualify. A flag requires both a
difference of at least ten percentage points and a share at least twice or
at most half the corpus share. An overrepresented domain must also appear
in at least three recipient sessions.

## Acting on a suggestion

1. Review a sample of the suggested theme locally. Check the source and
   target boundaries, including ambiguous and contradictory examples.
2. For an overrepresented domain, check whether common requests genuinely
   need it and whether several results repeat one answer. For an
   underrepresented domain, test queries that should find its facts.
3. Compare [search modes](search.md) on the same held-out queries. Look at
   relevant results, duplicates, unsupported questions and latency. Preserve
   the current routing if the proposed change does not improve the results.

Corpus share is a diagnostic baseline. A small, frequently needed domain
may quite reasonably account for most requests.
