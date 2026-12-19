# Dassie architecture as built in 2024

Status: an analysis, written in December 2026, of the system as it was left in December 2024, across three repositories:

| Repository | Role | Last commit |
|---|---|---|
| [foureyes](https://github.com/bettlebrox/foureyes) | Chrome extension (Manifest V3) that captures pages | 2024-12-19 |
| [dassie-app-backend](https://github.com/bettlebrox/dassie-app-backend) | AWS CDK backend and LLM pipeline | 2024-12-20 |
| [explore-react](https://github.com/bettlebrox/explore-react) | Web app on Amplify | 2024-12-10 |
| [explore](https://github.com/bettlebrox/explore) | Archived Vue predecessor of explore-react | 2024-07-10 |

The replacement design is in [architecture.md](architecture.md).

## 1. Summary

Dassie 2024 was a personal "what am I learning" system. The extension captured the text of every page read. The serverless AWS backend turned those pages into summarised, embedded articles, grouped them into themes, and extracted an entity graph. The web app was for browsing themes, articles, search results and the graph.

The product ideas held up well. The infrastructure was enterprise-sized for one user, and the graph layer was the least mature part.

## 2. System diagram

```
 Chrome (foureyes MV3 extension)                         Browser (explore-react on Amplify Hosting)
  content.js ─ page text + screenshot                      Dashboard · Theme details · Articles · Search · Graph
  sw-navigation ─ navigation events, @d omnibox            Chatbot (calls OpenAI directly from the browser)
  side panel ─ Cognito sign-in                                       │
        │ SigV4 (Cognito identity pool → IAM role)                   │ SigV4
        ▼                                                            ▼
 ┌──────────────── API Gateway REST  t6pwh7x1a9/prod  (IAM auth on every method) ────────────────┐
 │ POST /navlogs   GET /articles   GET /search/{q}   GET|POST /themes   GET|DELETE /themes/{t}   │
 │ GET /themes/{t}/graph   DELETE /themes/{t}/related/{article_id}                               │
 └───────┬───────────────────────────────────┬───────────────────────────────────────────────────┘
         ▼                                   ▼
   add_navlog ──► DynamoDB navlog table      read/write Lambdas ──► Aurora Postgres + pgvector
   (no VPC)      TTL 90d, stream ──► archive_navlog ──► S3 (Glacier after 1 year)
                         │
     EventBridge cron (:27 and :47 past each hour, 08:00–21:00 UTC)
                         ▼
   build_articles ──► OpenAI (summary, themes, embedding, entities) ──► DSPy (RDF → openCypher) ──► Neptune
   build_themes   ──► OpenAI (theme summaries) ──► Postgres
   add_theme ──► EventBridge bus ──► process_theme ──► EventBridge bus ──► process_theme_graph ──► Neptune

   Everything except add_navlog and archive_navlog runs in a VPC (2 AZs, public and private subnets)
   with a NAT instance (t3.micro), a bastion host (t2.micro), S3 and DynamoDB gateway endpoints,
   Aurora Serverless v2 (0.5–16 ACU), and Neptune (t4g.medium, now commented out of the CDK code).
   Datadog (EU) is attached via Lambda layers; Langfuse traces LLM calls.
```

## 3. Components

### foureyes (extension)

- **Page capture:** `content.js` sends each page's title, URL, `innerText` and `innerHTML`. The service worker truncates the text and HTML to 5,000 characters each and posts the result as a `content` navlog.
- **Navigation events:** a `navigation` navlog is posted on every completed or committed navigation.
- **Omnibox:** typing `@d` searches themes, or adds a new one and opens it in the web app.
- **Auth:** Amplify JS with the Cognito user pool, with tokens kept in `chrome.storage`. Sign-in happens through the web app, which passes auth state to the extension via `window.postMessage`.
- **Endpoint:** hardcoded. `amplify_outputs.json` is git-ignored, so the extension can't be built from the repository alone.

### API layer

- API Gateway REST with IAM authorisation on every method. A resource policy only allows the Amplify app's authenticated role, plus unauthenticated `OPTIONS` requests.
- The policy has the API's own ID written in by hand ("needs to be manually updated if API recreated"), so a fresh deploy needs two passes.
- `search` and `add_theme` had provisioned concurrency (always-on Lambda instances) with auto-scaling, scaled to zero at 20:00 Dublin time. The matching scale-up schedule is commented out.

### Processing (12 handlers, Python 3.12)

| Lambda | Trigger | Does |
|---|---|---|
| `add_navlog` | POST /navlogs | Validates, writes to DynamoDB, uploads screenshots to S3 under the caller's Cognito identity ID |
| `archive_navlog` | DynamoDB stream (REMOVE) | Archives deleted or expired navlogs to S3 as JSON |
| `build_articles` | Cron at :27 (container image, 5 min timeout) | Turns content navlogs from the last 2 days into articles, tracks browse sessions, extracts the entity graph, deletes processed navlogs |
| `build_themes` | Cron at :47 | Refreshes popular themes that have new articles. Creates themes from tab sessions (more than 3 articles) and Google search sessions |
| `add_theme` → `process_theme` → `process_theme_graph` | POST /themes, then EventBridge | Creates a custom theme, finds related articles by embedding, summarises them, then writes theme→article edges to Neptune |
| `get_themes`, `get_articles`, `search`, `get_theme_graph` | GET | Reads |
| `del_theme`, `del_related` | DELETE | Deletes a theme, or unlinks an article from a theme |

`sumit.py` and `themify.py` are old batch scripts left in the Lambda folder. `get_navlogs.py` exists but has no API route.

### AI pipeline per article

1. gpt-3.5-turbo writes a summary of up to 100 words and up to 3 themes, in JSON mode.
2. text-embedding-ada-002 produces a 1536-dimension embedding.
3. tiktoken counts the tokens.
4. Themes: the article's own themes are merged with the 3 nearest existing themes (cosine similarity above 0.8) and linked.
5. Graph: gpt-4o-mini extracts the entities as RDF Turtle using DBpedia vocabulary. A DSPy ChainOfThought module, tuned with saved examples, converts that to openCypher, which runs against Neptune. A clean-up pass then merges nodes with the same name and label.

Themes are summarised with gpt-3.5-turbo as a common theme plus disagreements. Text over 15k tokens is split, and only the first chunk is summarised.

### Storage

- **DynamoDB:** an intake buffer (`id` key, a `type` index, 90-day TTL).
- **Aurora Postgres with pgvector:** the system of record (see section 5). The schema was managed by Alembic, with 18 migrations run by hand.
- **Neptune:** a separate entity graph keyed by article ID.
- **S3:** one bucket for screenshots and one for the navlog archive.

### explore-react (web app)

- Vite + React 18, MUI, react-query, react-router and React Flow (graph view, laid out with d3-force).
- Routes: dashboard, theme details, articles, search, profile. The command bar can send a theme to Google, Claude or Perplexity.
- Amplify Gen 2 is used only for auth (Cognito with Google sign-in). Its data resource is the untouched Todo sample.

## 4. Key flows

1. **Capture:** page load → `content.js` → service worker → `POST /api/navlogs` → DynamoDB.
2. **Articles (hourly):** content navlogs → the article is found or inserted by URL. It's summarised again only if it has no summary or was created more than 90 days ago → browse session and visit tracked → entity graph extracted unless the article's Neptune node already exists → navlog deleted.
3. **Themes (hourly):** existing themes of type TOP, ARTICLE, RECURRENT or SPORADIC with more than 2 article links in the last day are re-summarised if an article arrived since. Then tab sessions from the last hour become TAB_THREAD or SEARCH_TERM themes. Each summary also creates "recurrent" (similar) and "sporadic" (contrasting) related themes.
4. **Custom theme:** omnibox or web app → `add_theme` (202) → event → `process_theme` (nearest articles + summary) → event → `process_theme_graph`.
5. **Search:** query embedding → articles and themes with cosine similarity above 0.5.
6. **Graph view:** theme name → `(Theme)-[:RELATED_TO]->(Article)-[:SOURCE_OF]-(entity)`, keeping entities linked to more than 3 of the theme's articles, plus their neighbours → converted to React Flow nodes and edges.

## 5. Data model

**Postgres:**

- `article`: title (lowercased and URL-encoded), type (article or search result), summary, text, URL, embedding(1536), token count, image, source navlog.
- `theme`: title, source (one of 9 `ThemeType` values), summary, embedding, average distance between the theme and its articles.
- `browse` (one per tab) and `browsed` (visit counts per tab and article).
- `association` (theme ↔ article).
- `recurrent` and `sporadic` (theme ↔ theme).

No table has a user column, so the model only supports one user.

**Neptune:** `Article` nodes (`domain=dassie_browse`), entity nodes with labels chosen by the LLM (`domain=dassie_subject`), `SOURCE_OF` edges from articles to entities, LLM-chosen relationship types between entities, and `Theme`-`RELATED_TO`→`Article` edges. Every node carries a comma-separated list of Langfuse trace IDs.

**Identity:** a theme's title doubles as its key. It's lowercased and URL-encoded, so "Graph DBs" and "graph dbs" collide, and the API looks themes up by title.

## 6. Security

- **Strengths:** IAM authentication end to end, secrets in Secrets Manager, databases in private subnets, encrypted storage, an API access log with the Cognito identity, and GitHub Actions using OIDC instead of stored AWS keys.
- **Leaked OpenAI key, backend:** since commit `1d7b2dc` (2024-11-20), `process_theme_graph.py` logs the OpenAI key (Secrets Manager secret `dassie/prod/openaikey`) at INFO level. That puts it in CloudWatch Logs, which never expire by default, and in Datadog. The key must be revoked.
- **Possible OpenAI key exposure, web app:** `explore-react`'s `Chatbot` (rendered on every theme page) calls OpenAI from the browser with `import.meta.env.VITE_OPENAI_API_KEY`. Vite copies `VITE_` variables into the built JavaScript. If the variable was set in the Amplify build, the key is readable by anyone who loads the site. Check the Amplify app's environment variables, and revoke that key too if it was set.
- **Graph query injection:** every Neptune query was built by pasting strings, including queries written by the LLM from untrusted page text. Prompt injection on a visited page could in principle delete graph data.
- **Committed to a public repository:** a home IP address in the bastion's SSH rule, the AWS account ID, and a Langfuse public key.
- **Wide-open CORS:** `*` on every response. With IAM authentication this mostly matters for error responses.

## 7. Infrastructure and operations

- **CDK stacks:** Dependencies (Lambda layers and secret references), Infra (VPC, NAT, bastion, Aurora, DynamoDB, Neptune security groups), Python (Lambdas, API, events, Datadog) and Permissions (grants, including to the Gitpod workspace's IAM role).
- **Cost drivers, always on:** Neptune (an instance, never serverless), the Aurora minimum of 0.5 ACU, the NAT and bastion instances, the provisioned Lambda concurrency during the day, and Datadog.
- **Signs the system was half torn down:** the Neptune cluster is commented out but its endpoint is still hardcoded, and Postgres is restored from snapshot ARNs ending in placeholder names (`replace`, `replace1`).
- **Build:** dependencies are split across two Lambda layers to stay under the zip size limit, with an x86 versus `linux_arm64` mismatch that was never verified. `build_articles` is a container image because of DSPy's size. Each deploy stamps the git commit count into the version.
- **CI:** one GitHub Actions job runs `pytest` with AWS OIDC. Integration tests are skipped in CI. It can't pass as of December 2026, because the pinned `litellm==1.49.1` is no longer on PyPI.
- **Dev environment:** Gitpod/devcontainer (Python 3.12.8, CDK, Docker-in-Docker), `sam local` (via `local.json`), and Jupyter notebooks for prompt work and Neptune exploration.
- **Observability:** Datadog APM and logs, Langfuse traces for LLM calls, and API Gateway access logs. That's two overlapping monitoring systems.

## 8. Assessment

### Ideas worth keeping

- Passive capture with no effort, and the extension's `@d` omnibox for quick capture and search.
- Browse sessions as context: tab sessions and search sessions were a good way to infer intent.
- Themes as the main thing to browse, plus user-added themes that get filled from what's been read.
- Summaries per article and per theme, and the graph view.
- DynamoDB as a cheap buffer with archive, so capture is separate from the LLM processing.

### Structural problems

| Area | Problem |
|---|---|
| Cost and complexity | Six always-on or provisioned pieces for one user. Three data stores (DynamoDB, Postgres, Neptune) holding overlapping copies of the same knowledge |
| Two parallel knowledge models | Themes and articles in Postgres, entities in Neptune, joined only by article ID and theme name. Themes never use entities, and the graph only enriches the graph view |
| Graph quality | Entity types and relationships chosen freely by the LLM, duplicates merged only by exact name, three LLM steps chained (RDF → DSPy → Cypher), unchecked query execution |
| No sense of time | Articles and themes are overwritten in place. Nothing records how a theme changed or when a fact was learned. Re-summarising depends on `created_at`, which a column default bug (`default=datetime.now()`, evaluated once at import) makes unreliable |
| Theme sprawl | Nine theme types, and every summary creates up to 6 new related themes. Titles double as identifiers |
| Fragile wiring | Hardcoded ARNs, account ID, endpoints and API ID. EventBridge chains keyed on HTTP status codes. Several error responses API Gateway can't send |
| Maintainability | A 270-line dump of every installed package as the requirements file, template READMEs, dead code, and tests that need network access to load (`tiktoken` downloads its encoding at import) |

### Known bugs

- `themes_service.upsert_theme_from_summary` reads `related_articles[0]` when `related_articles` is `None`.
- `process_theme_graph` sends the same theme update once per related article and never increments `processed_articles`.
- `build_themes` reads `theme.related[0]` without checking that the theme has related articles.
- `add_navlog`, `get_themes` and `search` can return a dict or exception object as the response body, which API Gateway can't send. `add_navlog` also requires `url` without listing it among the required fields.

## 9. How the new design addresses this

| 2024 | New design ([architecture.md](architecture.md)) |
|---|---|
| Postgres, Neptune and DynamoDB as knowledge stores | **One store:** Neo4j AuraDB Free. DynamoDB stays only as the intake buffer |
| Articles and themes overwritten in place | **Graphiti episodes** with time-stamped facts: new information supersedes old facts without deleting them |
| RDF → DSPy → Cypher, merged by name | **Graphiti extraction** with custom entity types, and merging by embeddings plus an LLM check |
| Browse sessions in two Postgres tables | **Sagas**: each session is an ordered chain of episodes in the graph |
| Nine theme types, auto-created related themes | **Learned themes** come from communities. **Curated themes** are ones the user creates or confirms, and extraction never overwrites them |
| VPC, NAT, bastion, provisioned concurrency, Datadog | All removed. Lambdas run outside a VPC. Langfuse only |
| Chatbot calling OpenAI from the browser | Dassie's own **authenticated MCP endpoint**, so Claude and other agents query the memory server-side |
| Extension, web app and Cognito auth | **Kept**, with the same API routes, so the clients change little |
