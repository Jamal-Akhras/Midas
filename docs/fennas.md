# Running Midas behind Fennas

[Fennas](https://github.com/Jamal-Akhras/fennas) is a policy and audit
gateway for LLM traffic: per-tenant budgets reserved before every call,
a field allowlist, PII redaction, and an audit trail hashed into
Merkle trees and signed with Ed25519. Midas can run every OpenAI- and
Anthropic-format model call through it. Nothing in Midas requires it:
the defaults talk to the vendors directly, and the demo path and CI never
touch a network.

## Why

Midas already caps AI spend (`DAILY_SPEND_LIMIT_USD`) and prices every
call in its write-ahead cost log from `routing.yaml`. Both live inside the
Midas process, so a Midas bug can defeat both: the July 2026 ledger race
showed in-process accounting going wrong, and the price table was stale
for months without anyone noticing. Fennas puts the budget outside the
process (a reservation is taken before the vendor is called, from a price
catalog Midas does not own) and returns what it charged in a header, which
Midas stores next to its own estimate. Two independent ledgers; a
`cost.divergence` audit event when they disagree by more than 25%.

It does nothing for returns. It is a safety and accountability layer.

## Setup

1. **Run Fennas** (0.1.0; see its README for `java -jar fennas.jar init`,
   which writes `fennas.yaml` and `fennas.env`, or run the container
   image `ghcr.io/jamal-akhras/fennas:0.1.0`). Give Midas its own tenant with a
   daily budget above the Midas cap (see "Running it for Midas") and cost
   reporting on:

   ```yaml
   providers:
     openai:    { format: openai,    baseUrl: "https://api.openai.com/v1" }
     anthropic: { format: anthropic, baseUrl: "https://api.anthropic.com" }

   models:
     # a budget needs maxOutputTokens on every model the tenant uses;
     # default and cap are required, floor is optional (256 if omitted)
     gpt-4o:            { provider: openai,    upstream: "gpt-4o",
                          maxOutputTokens: { default: 6000, cap: 6000, floor: 6000 } }
     gpt-4o-mini:       { provider: openai,    upstream: "gpt-4o-mini",
                          maxOutputTokens: { default: 6000, cap: 6000, floor: 6000 } }
     claude-opus-5-5:   { provider: anthropic, upstream: "claude-opus-5-5",
                          maxOutputTokens: { default: 6000, cap: 6000, floor: 6000 } }
     claude-sonnet-5-5: { provider: anthropic, upstream: "claude-sonnet-5-5",
                          maxOutputTokens: { default: 6000, cap: 6000, floor: 6000 } }
     claude-haiku-5-5:  { provider: anthropic, upstream: "claude-haiku-5-5",
                          maxOutputTokens: { default: 6000, cap: 6000, floor: 6000 } }

   tenants:
     midas:
       models: [gpt-4o, gpt-4o-mini, claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5]
       dataClass: internal
       budget: { limit: 10.00, period: daily }   # above DAILY_SPEND_LIMIT_USD
       showCosts: true
   ```

   This shows only the keys Midas cares about. Merge it into the file
   `init` writes, which also carries the policy, data-class and audit
   sections the gateway needs to start.

   Model names must match `midas/providers/routing.yaml`, because Midas
   sends the routing name as the `model` field. Prices come from
   Fennas's catalog unless you set them per model.

2. **Point Midas at the gateway** in `.env`. The vendor keys move into
   Fennas's own configuration; Midas holds only the tenant key:

   ```env
   OPENAI_BASE_URL=http://127.0.0.1:8080/v1
   OPENAI_API_KEY=fen_...           # the midas tenant key, printed by `fennas.jar init`
   ANTHROPIC_BASE_URL=http://127.0.0.1:8080/anthropic
   ANTHROPIC_API_KEY=fen_...        # the same tenant key
   ```

   Midas sends OpenAI calls to `{OPENAI_BASE_URL}/chat/completions` and
   Anthropic calls to `{ANTHROPIC_BASE_URL}/v1/messages`. Every field it
   sends (`model`, `max_tokens`, `messages`, `tools`, `response_format`,
   `system`) is on Fennas's allowlist; Midas does not stream.

3. **Gemini** stays direct. Fennas speaks the OpenAI and Anthropic wire
   formats only. Either leave `GEMINI_API_KEY` empty (the router falls
   through to the other providers, which is what happened in practice in
   July 2026 anyway) or accept that Gemini calls bypass the gateway.

## What Midas records

- `cost_events.gateway_cost_usd`: the `X-Fennas-Cost` value for the
  call, `NULL` for direct vendor calls. `midas stats` reports
  `gateway_spend_30d` beside `ai_spend_30d`.
- `cost.divergence` audit events when the gateway's charge and the
  `routing.yaml` estimate differ by more than 25%: one of the two price
  tables is wrong, and the trail says which call exposed it.
- Cached prompt tokens (`usage.prompt_tokens_details.cached_tokens`, part of
  `prompt_tokens`) are priced at the model's optional `price_cached_in` in
  `routing.yaml`, falling back to `price_in`. `cost_events.tokens_in` stays
  the total prompt; the cached count is `router_decision.cached_tokens_in`
  on the call's `model_calls` row.
- Over-budget refusals arrive as HTTP 429 in the vendor's own error
  shape. The router treats them as a `ProviderError`, falls through to
  the next candidate (which, behind the same tenant, is also refused),
  and the stage fails loudly: no silent degradation to another provider.

## Running it for Midas

Reviewed settings for the Midas tenant, stated as guidance:

- **Mount a host folder** for the config, keys and audit trail. Without a
  mount the container has no config, and its audit trail and budget history
  are lost when it is recreated. The container reads its config from a
  fixed path inside the image; see the Fennas deploy guide for it.
- **Model names** `gpt-4o` and `gpt-4o-mini` must be listed under exactly
  those names. Midas's routing file is fingerprinted and must not be
  renamed to suit the gateway.
- **Output limit.** A budget needs `models.<name>.maxOutputTokens`; without
  it the gateway refuses to start. Set `cap` to at least 6000 (Midas's
  deep-research stage asks for 6000) and `floor` equal to `cap`, so a call
  that does not fit the budget is refused with a 429 instead of answered
  with shortened output, which would break Midas's JSON parsing.
- **Redaction.** Give Midas its own policy without card redaction. The
  default `redact: card` replaces card-like digit runs in prompts with
  placeholders before the model sees them. Change it for the Midas tenant
  only, not for every tenant.
- **Provider timeout** of 5 minutes. The default is 2, equal to Midas's own
  per-call timeout.
- **Budget** comfortably above Midas's own daily cap. The gateway reserves
  cost before each call from the request size and the output allowance
  (roughly $0.81 for a 300 KB `gpt-4o` request with 6000 output tokens),
  and its budget day is UTC.
- **Admin port** (8081): do not publish it for Midas's use. Midas needs
  only the traffic port (8080).
- **Switching on.** Set the base URL and the tenant key in `.env` together,
  in one save. To roll back, restore the vendor key and delete the base-URL
  line (do not leave it blank).
- **Trace ids.** Midas does not store the gateway's trace id
  (`X-Fennas-Trace-Id`); correlate by time and cost in the audit trail.

## Verifying

```bash
midas run ACME            # with real keys and the gateway configured
midas audit --limit 20    # look for cost.divergence; absence means the ledgers agree
java -jar fennas.jar audit verify --public-key <key> <dir>   # Fennas's own trail still verifies
```

Compare the gateway's record of the run against `midas audit`: the two
were produced by different processes and should tell the same story.

## Limits

- The config keys above follow Fennas 0.1.0; check its README if you run
  a later version.
- Latency adds milliseconds per call, irrelevant at Midas's cadence.
- Redaction and data-class controls add nothing for market-data prompts;
  the budget, the independent price catalog and the signed trail are the
  point.
