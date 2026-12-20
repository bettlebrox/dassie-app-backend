# Phase 1 trial: Graphiti memory graph on Neo4j AuraDB Free

This trial checks whether [Graphiti](https://github.com/getzep/graphiti) turns a week of my real browsing into a memory graph worth keeping, and what it costs. See [docs/architecture.md](../docs/architecture.md) for the design it tests.

It runs on my own machine. No AWS backend is needed, but by default the models run on Amazon Bedrock in my AWS account: Claude Haiku 4.5 for extraction and Amazon Titan Text Embeddings V2 for embeddings. No OpenAI or Anthropic key is needed.

| File | What it does |
|---|---|
| `capture_server.py` | Local stand-in for `POST /api/navlogs`. The extension posts to it, and it appends each page to `navlogs.jsonl` |
| `export_navlogs.py` | Alternative: exports content navlogs from the 2024 DynamoDB table, if it still has recent ones |
| `../dassie/` | Code shared with the deployed backend: `navlogs.py` (filtering and sessions), `entity_types.py`, `graph.py` (builds Graphiti from `.env`), `bedrock.py` (a Converse client for Nova and other non-Claude models, the Titan embedder and a no-op reranker) and `episodes.py` |
| `check_setup.py` | One quick call each to Neo4j, the embedder and the model, to catch setup problems before an ingest |
| `ingest.py` | Adds each page to Graphiti as an episode in its session's saga. Records tokens, time and output per page in `metrics.csv`. Resumable |
| `report.py` | Cost per page and per month, graph size, days until AuraDB Free is full, most connected entities, communities, sample searches |
| `compare.py` | Two named runs side by side: cost, speed, duplicate entities, repeated facts, and the same pages as each model read them |

## 1. Set up

1. Create a free instance at [Neo4j Aura](https://console.neo4j.io) (AuraDB Free). Keep the connection URI and the generated password: Aura shows the password only once.
2. Set up Bedrock (the default `LLM_PROVIDER=bedrock`):
   - In the Bedrock console for your region (default `eu-west-1`), check that **Claude Haiku 4.5** and **Titan Text Embeddings V2** are available and enabled for the account. Claude goes through the `eu.` inference profile; for better extraction at about three times the cost, set `LLM_MODEL=eu.anthropic.claude-sonnet-4-6`.
   - Sign in with AWS credentials allowed to call Bedrock (for example `aws sso login` or an `AWS_PROFILE`). Nothing goes in `.env` for this.
   - Keep `LLM_MODEL` empty or set it to a model that accepts a forced tool call: Claude Haiku 4.5, Sonnet 4.6 or Opus 4.6, or Amazon Nova (`eu.amazon.nova-2-lite-v1:0`, `eu.amazon.nova-pro-v1:0`). Claude Opus 5.5 and Sonnet 5.5 refuse it, and the Claude 5.x models also need AWS Marketplace access.

   The other providers still work: `LLM_PROVIDER=anthropic` (Claude API key, plus an OpenAI key for embeddings) or `openai`. If you use OpenAI, create a **new** key: the 2024 key was logged in plain text, so revoke it.
3. Install, with Python 3.12 or later:

   ```bash
   cd trial
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env    # then fill in .env
   ```

4. Check the setup: `python check_setup.py` makes one call each to Neo4j, the embedder and the model, for a fraction of a cent.

Step-by-step instructions for everything, including capture, are in [docs/runbook.md](../docs/runbook.md).

## 2. Capture a week of browsing

**Option A: local capture (most likely).** Run the capture server and leave it running:

```bash
python capture_server.py
```

Then point the `foureyes` extension at it. In `workers/sw-navigation.tsx` the endpoint is hardcoded. Change it to the commented-out local address:

```ts
endpoint: "http://localhost:3000",
```

Rebuild the extension (`npm run build`) and reload it in `chrome://extensions`.

The extension only posts while you're signed in (`isLoggedIn()` checks Cognito). If the 2024 Amplify/Cognito setup has been deleted, sign-in will fail and nothing is posted. For the trial, the simplest workaround is to make `isLoggedIn()` return `true` in that local build. The capture server ignores authentication, and it only listens on 127.0.0.1.

**Option B: export from DynamoDB.** Only useful if the extension has been posting to AWS in the last 90 days:

```bash
python export_navlogs.py <navlog-table-name> navlogs.jsonl
```

## 3. Ingest

Check what would be ingested, with no database or LLM calls:

```bash
python ingest.py navlogs.jsonl --dry-run
```

Start small, check the cost, then do the rest:

```bash
python ingest.py navlogs.jsonl --limit 5
python report.py --input-price <$ per 1M input tokens> --output-price <$ per 1M output tokens>
python ingest.py navlogs.jsonl
```

`ingest.py` can be stopped and rerun at any time. Pages already ingested (listed in `state.json`) are skipped, and failed pages are retried. During capture week, running it once a day is enough.

Each page takes several LLM calls: extraction, entity resolution, fact resolution and summaries. Expect seconds per page, not milliseconds. Token counts come from the default model's client. Embedding calls are not counted.

## 4. Judge the result

```bash
python report.py --input-price ... --output-price ... --graph --communities \
  --search "<something I read about this week>" --search "<another>"
```

Also browse the graph in Neo4j Aura's Explore or Query tool, for example:

```cypher
MATCH (e:Entity)-[r:RELATES_TO]-(f:Entity) RETURN e, r, f LIMIT 200
```

**Go/no-go questions:**

1. **Entities:** are they what the pages were about, or page furniture (cookie banners, site names, "article")?
2. **Deduplication:** does one thing stay one node across pages ("Neo4j", "Neo4j AuraDB", "Aura")?
3. **Facts:** are the `RELATES_TO` facts true to the pages, and useful?
4. **Themes:** do the communities match the topics I actually spent the week on?
5. **Search:** do searches for things I read return the right facts?
6. **Cost:** is `llm_cost_per_30_days` acceptable? Pass the model's current per-million-token prices from the [Bedrock pricing page](https://aws.amazon.com/bedrock/pricing/) as `--input-price` and `--output-price`. Embedding calls aren't in `metrics.csv`; check them in AWS Cost Explorer. If it's too high, try a higher minimum text length.
7. **Capacity:** `days_until_aura_free_full` says when phase 5 (self-hosting) is needed.

## 5. Compare models

Ingest the same pages with two models, each as a named run. A run has its own graph partition (`dassie-trial-<run>`), `state-<run>.json` and `metrics-<run>.csv`, so both fit in one AuraDB instance without mixing:

```bash
python ingest.py navlogs.jsonl --limit 50 --run haiku --model eu.anthropic.claude-haiku-4-5-20251001-v1:0
python ingest.py navlogs.jsonl --limit 50 --run nova  --model eu.amazon.nova-2-lite-v1:0
python compare.py haiku nova --price haiku=<in>,<out> --price nova=<in>,<out> --pages 5
```

Prices are per million tokens, from the [Bedrock pricing page](https://aws.amazon.com/bedrock/pricing/). `compare.py` only reads Neo4j, so it costs nothing. What to look at:

- **Repeated facts:** the share of facts that restate another one. Graphiti should merge these; a model that fails its merge step leaves them in. Above a few percent, the graph fills with noise.
- **Same-name and similar-name duplicates:** one thing split across nodes.
- **Cost per page and per 30 days:** a model that is cheaper per token can still cost more per page if it loops.
- **The pages side by side:** are one model's entities and facts closer to what the page says?

`report.py --run nova --graph` reports on one run as usual.

In a three-page smoke test (December 2026), Nova 2 Lite once restated one page's facts about 140 times (53% of its facts were repeats) and gave invalid answers in Graphiti's fact-merging step; two reruns of that page were clean. Haiku 4.5 had no repeats. Cost per page came out about the same, because the runaway page used five times the tokens.

## Clean up

All trial data is in the `GROUP_ID` partition. To remove it in the Aura query tool:

```cypher
MATCH (n {group_id: 'dassie-trial'}) DETACH DELETE n
```

`navlogs.jsonl` holds the text of pages you read. It's git-ignored. Delete it when the trial is over.

## Tests

```bash
pytest
```

These cover session building, filtering and the report maths. They need no database, AWS account or API keys.
