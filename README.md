# agent-spend-cap

[![test](https://github.com/Tori-TIC/agent-spend-cap/actions/workflows/test.yml/badge.svg)](https://github.com/Tori-TIC/agent-spend-cap/actions/workflows/test.yml)

A local proxy that stops an AI agent's model calls once a daily or monthly spend limit is reached.

Agents that resend their whole conversation on every call can turn a small task into a large bill, and a limit inside the agent is a setting the agent can be wrong about. This puts the limit in a separate process the agent cannot edit. Python standard library only, one file, no install.

```bash
python spendcap.py --upstream https://api.openai.com --daily 5 --monthly 50 --prices prices.json
```

Then point your agent's base URL at `http://127.0.0.1:8787` instead of the provider. Your API key still travels in the request headers to the provider as usual; the proxy never stores it.

Not sure what a run would cost? Try the [agent cost estimator in your browser](https://own.ticassociation.com/docs/agent-cost-estimator/?via=f11): it shows why long runs cost more than their step count suggests and the step where a cap would stop them.

## What it does

- Forwards OpenAI-compatible requests, including streamed responses, to the upstream you choose.
- Reads token usage from each response (`prompt_tokens` and `completion_tokens`, or `input_tokens` and `output_tokens`), prices it from your price file, and adds it to a ledger saved after every request.
- Once spend for the UTC day or month reaches the cap, answers HTTP 429 with `{"error": {"type": "spend_cap", "message": "..."}}` and does not call the provider.
- `GET /_spend` returns today's and this month's totals and the caps.
- Refuses to start if the state file exists but cannot be read, instead of forgetting what was spent.

## Honest limits

- Prices come from your file. Keep them current. A model with no entry uses `default`, and with no `default` it is billed at a deliberately high built-in rate, so a missing price over-counts instead of under-counting.
- If a response carries no usage, the cost is estimated at four characters per token.
- The cap is checked before a request. One request already in flight can finish after the cap is hit, so the last call may overshoot a little.
- This is not a security boundary. Anyone who holds your API key can still call the provider directly. Also set a hard limit in the provider's own dashboard.
- Only successful responses (HTTP 2xx) are counted.
- If the agent hangs up in the middle of a stream, the proxy stops the upstream call and charges an estimate for what had arrived.

## Prices file

USD per million tokens. See `prices.example.json`.

## Tests

```bash
python -m unittest discover -s tests
```

17 tests cover pricing, day and month rollover, persistence, a corrupt state file, usage parsing from JSON and from streams, blocking at the cap without reaching the upstream, a streamed response end to end against a local fake provider, and agents that hang up before the answer is finished.

## Contribute, or send your AI

Pick an [open issue labelled `agent-ready`](https://github.com/Tori-TIC/agent-spend-cap/issues?q=is%3Aopen+label%3Aagent-ready). [AGENTS.md](AGENTS.md) has the test command and what the proxy must never get wrong, for people and coding agents alike.

## License

MIT. Maintained by TIC Association, who make [EGO x REST](https://own.ticassociation.com/?via=f11): drafts are free and nothing publishes until you say yes.
