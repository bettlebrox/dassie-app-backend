# Dassie architecture (2026 revival)

Status: proposed, December 2026. This replaces the 2024 design described by the code on `main`.

## Goals

- **Personal memory of what I read.** Dassie is for one user. Everything read in the browser accumulates as a knowledge graph of memories by default.
- **Free or near-free to run.** No always-on databases, NAT instances or bastion hosts. The main running cost should be LLM calls.
- **Low maintenance.** Fewer moving parts than 2024, managed services where they are free, and no hand-built graph plumbing (entity resolution, deduplication, query generation) that a library already does.
- **Usable by agents.** The memory graph should be reachable over MCP, so that Claude or another agent can use it as context.

## Decisions

| Decision | Choice | Why |
|---|---|---|
| Audience | Single user | Personal tool, no multi-user isolation needed |
| Store of record | Neo4j AuraDB Free, a native graph | Memories accumulate as a graph. Cypher, vector and full-text indexes in one store, so Postgres goes |
| Memory pipeline | [Graphiti](https://github.com/getzep/graphiti) (`graphiti-core`) on Neo4j | Entity and fact extraction, embedding-based entity resolution, time-stamped facts that invalidate older ones, and hybrid search, all already built |
| Models | Claude Haiku 4.5 on Amazon Bedrock (EU inference profile) for extraction; Amazon Titan Text Embeddings V2 on Bedrock for embeddings; no cross-encoder reranker (Graphiti's default search uses reciprocal rank fusion) | Lambdas call Bedrock with their IAM role, so there is no OpenAI or Anthropic key to store, rotate or leak. Graphiti's Claude client forces tool use, which Claude Opus 5.5 and Sonnet 5.5 reject. The 5.x models also need AWS Marketplace, which the account can't use at present; Haiku 4.5, Sonnet 4.6 and Opus 4.6 work |
| Hosting | Trimmed AWS | Keeps the extension and the web app's Cognito sign-in working unchanged |
| Existing data | Start fresh | The old store was torn down, and the embedding model changes anyway |
| Growth path | Self-hosted Neo4j Community (Oracle Always Free or a small VPS) when AuraDB Free fills | Neo4j to Neo4j is a connection change, not a code change |

### Rejected

- **Postgres with plain graph tables:** the graph should be the primary model, not a view built from tables.
- **Postgres with Apache AGE:** not offered on RDS/Aurora, Neon or Supabase as far as we could find, only on Azure.
- **Amazon Neptune (current or Serverless):** never scales to zero (1 NCU minimum), needs a VPC (which brings back NAT and the bastion), and Graphiti would also need OpenSearch Serverless for full-text search.
- **FalkorDB Cloud Free:** 100 MB in memory, no persistence, deleted after 7 days idle.
- **Kuzu (embedded):** abandoned in October 2025.
- **Unity Catalog's ontology prototype:** built for curated enterprise definitions, with keyword-only search and a JVM server. We borrow two ideas from it instead: the learned/modeled split, and an MCP endpoint.

## Components

```
foureyes (Chrome extension)           explore-react (Amplify web app)        Claude / other agents
        │  SigV4 (Cognito identity pool)        │  SigV4                              │  MCP (authenticated)
        ▼                                       ▼                                     ▼
                         API Gateway (REST, IAM auth)  ──────────────►  mcp Lambda (Dassie's own MCP tools)
        │ POST /api/navlogs                     │ GET /api/search, /api/themes…        │
        ▼                                       ▼                                     │
  add_navlog Lambda ──► DynamoDB (intake buffer, TTL)        read Lambdas ◄───────────┘
                               │                                  │
                               ▼  scheduled (hourly)              │
                      ingest Lambda ── Graphiti ──► Neo4j AuraDB Free ◄──┘
                               │
                               └──► Amazon Bedrock: Claude + Titan embeddings (IAM role, via Langfuse tracing)
```

Kept from 2024: Cognito/Amplify auth, API Gateway with IAM auth, Lambda, DynamoDB as the intake buffer (with the S3 archive of expired items), and Langfuse.

Removed: Aurora Postgres and pgvector, Neptune, the VPC, the NAT instance, the bastion host, provisioned concurrency, Datadog, DSPy, Alembic, and the EventBridge chain (`add_theme` → `process_theme` → `process_theme_graph`).

Lambdas run outside a VPC and reach AuraDB over TLS. The Neo4j credentials are kept in Secrets Manager.

## Memory model

Graphiti owns the core graph: **episodes** (raw input), **entities** with summaries and embeddings, **facts** (edges between entities, each with valid-from and invalidated-at times), and **communities**. Dassie maps onto it like this:

| Dassie concept | Graphiti construct |
|---|---|
| A page read (content navlog) | Episode: body = page text, `reference_time` = when it was read, `source_description` = URL and title |
| A browsing session in one tab | Saga: the ordered episodes of one tab thread or search session |
| Search terms (a Google results page) | Episode of its own, linked to its saga, so a session's topic is recorded |
| Themes (learned) | Communities (`build_communities`) and frequently linked entities |
| Themes I add or confirm (modeled) | An Entity node with the extra label `Theme` and `curated = true`. Never written by extraction. Its pages and entities are found by searching the graph for its title |
| Everything | One `group_id`, for example `dassie` |

The **learned/modeled split** (borrowed from Unity Ontology): anything the LLM extracts is *learned* and can be superseded by later facts. Themes I create or confirm are *modeled* and stay authoritative. Search and MCP results say which layer each item came from.

Custom entity types (Pydantic models passed to `add_episode`) start small: `Topic`, `Person`, `Organization`, `Product/Tool`, `Concept`, `Theme`. Everything else falls back to Graphiti's default entity type. `custom_extraction_instructions` tells the extractor to model what the page is about and ignore navigation, ads and boilerplate.

## Pipelines

**Capture.** The extension posts navlogs to `/api/navlogs`, unchanged. `add_navlog` validates them and stores content navlogs only. Navigation events get `202` and are not stored. Screenshots and page HTML are dropped: Graphiti uses neither.

**Ingest (replaces `build_articles` and `build_themes`).** An hourly scheduled Lambda:
1. Reads `content` navlogs. Skips text under the minimum length and pages that are probably noise (short dwell time, search-engine chrome, login pages).
2. Adds each page as an episode in order of capture time, in its tab's saga. A session that carries on into the next hour continues the same saga: the buffer keeps each tab's last saga and episode. Graphiti processes one episode at a time per `group_id`, so the run stops before the Lambda timeout and leaves the rest for the next hour.
3. Deletes the navlogs it processed. Failures stay in DynamoDB and are retried up to three times, then dropped, so one bad page can't cost model calls every hour.
4. Once a day, rebuilds communities to refresh the learned themes.

If Lambda's 15-minute limit proves too tight, move ingestion into a small container (Fargate Spot or the self-hosted box). The design doesn't depend on Lambda.

**Read API.** Keep the endpoints explore-react and foureyes already call, so they need little or no change:

| Endpoint | Backed by |
|---|---|
| `GET /api/search/{query}` | Graphiti hybrid search (semantic + BM25 + graph distance) |
| `GET /api/themes`, `GET /api/themes/{title}` | Theme entities and communities, with their related episodes |
| `GET /api/themes/{title}/graph` | Cypher subgraph around a theme, in the React Flow node/edge format the web app already uses |
| `POST /api/themes` | Creates a curated `Theme` entity (modeled layer) |
| `GET /api/articles` | Recent episodes |

**MCP.** Dassie exposes its own MCP tools (`search_memory`, `get_theme`, `get_entity`, `recent_reading`) behind the same IAM/Cognito authentication. Graphiti's reference MCP server has no authentication and must not be exposed.

## Cost

| Item | Expected cost |
|---|---|
| Neo4j AuraDB Free | $0, up to 200k nodes and 400k relationships. Deleted after 30 days with no activity (the hourly ingest keeps it active) |
| Lambda, DynamoDB, S3 | Free allowances or pennies at one user's volume |
| API Gateway, Cognito | Small. Check current pricing |
| Bedrock model calls | **The main cost.** Graphiti makes several Claude calls per episode, plus Titan embedding calls. Bedrock sets its own prices; check the Bedrock pricing page. Mitigate by filtering out noise pages and truncating page text |

The phase 1 trial measures the real LLM cost per episode and the graph growth per week. Those two numbers decide the model choice and when AuraDB Free will fill.

## Phases

1. **Trial (one week, local).** Run `graphiti-core` from a notebook or script against a fresh AuraDB Free instance, feeding it a week of my real browsing (exported from DynamoDB, or captured by pointing the extension at a local endpoint). Judge entity quality, deduplication, themes from communities, and cost per episode. Go/no-go on Graphiti.
2. **Backend rebuild.** *Built, not yet deployed:* `dassie/` (runtime) and `infra/` (CDK app, deploy steps in [infra/README.md](../infra/README.md)). New CDK stack without the VPC. Ingest Lambda, read Lambdas, theme curation endpoint, Neo4j secret, and dependencies split into runtime and dev. Fix the 2024 bugs that survive into the new code (error bodies, `add_navlog` validation). Still to do: delete the 2024 code (Postgres, Neptune, DSPy, the old CDK app) once its stacks are destroyed.
3. **Clients.** Check that explore-react's search, theme and graph views work against the new responses. Remove the leftover Amplify Todo data model. Put the extension's `amplify_outputs.json` setup into its README.
4. **MCP.** Authenticated Dassie MCP endpoint.
5. **Growth.** When AuraDB Free nears its cap: move to self-hosted Neo4j Community, prune or archive old episodes, or both.

## Before phase 1

- Check what is still running or billed in AWS account `559845934392` (Aurora, Neptune, the NAT instance, the bastion, snapshots), and delete what isn't needed.
- **Revoke the 2024 OpenAI API key.** `process_theme_graph.py` on `main` logs it in plain text. The new design doesn't use OpenAI.
- Check that Claude Haiku 4.5 and Titan Text Embeddings V2 are available and enabled on Bedrock in `eu-west-1`; otherwise choose a region where they are.
- Create the AuraDB Free instance and store its credentials in Secrets Manager.

## Open questions

- Is Claude Haiku 4.5's extraction quality good enough at its cost per episode? The trial decides; Sonnet 4.6 is the step up. Amazon Nova 2 Lite also runs (through `BedrockConverseClient`), but in a smoke test it once left a page's facts repeated many times; `trial/compare.py` measures this over 50 pages. Moving to a 5.x model would need Marketplace access and Graphiti's Claude client to stop forcing tool use.
- Is search good enough without a reranker? If not, try a Bedrock rerank model behind Graphiti's cross-encoder interface.
- How much page text to send per episode. The extension caps it at 5,000 characters today.
