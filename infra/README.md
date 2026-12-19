# Dassie backend (2026): deploy

This CDK app deploys the phase 2 backend described in [docs/architecture.md](../docs/architecture.md). It is separate from the 2024 app in the repository root. Leave that one in place until the 2024 stacks are destroyed: it's the easiest way to destroy them.

What it creates, in `eu-west-1`:

| Resource | Purpose |
|---|---|
| API Gateway REST API `prod` | The same routes the extension and explore-react call. Every route uses IAM auth. A resource policy lets the Amplify app's signed-in users call it |
| `add_navlog` Lambda | Stores content navlogs in the DynamoDB buffer. Navigation events get `202` and aren't stored. Screenshots and page HTML are dropped |
| DynamoDB `NavlogBuffer` | Pages waiting to be ingested, plus each tab's saga state. Emptied by every ingest run; a 30-day TTL clears pages that keep failing |
| `ingest` Lambda, hourly at :17 | Adds buffered pages to the graph with Graphiti, one page at a time, until about 3 minutes before its 15-minute limit. A page that fails 3 times is dropped |
| `build_communities` Lambda, daily at 03:41 UTC | Rebuilds Graphiti communities: the learned themes |
| 7 read-API Lambdas | Search, themes, theme graph, curated themes, recent articles |

All the Lambdas run from one container image built from `dassie/` by `infra/lambda.Dockerfile`. The graph Lambdas call Claude Haiku 5.5 and Titan Text Embeddings V2 on Bedrock with their IAM role. No model API keys are stored anywhere.

No VPC, NAT, bastion, Aurora or Neptune.

## Before the first deploy

1. **Neo4j AuraDB.** Use the trial instance or a new AuraDB Free instance. Store its connection in Secrets Manager. Run this with your own values, in a shell whose history you don't keep:

   ```bash
   aws secretsmanager create-secret --region eu-west-1 --name dassie/neo4j \
     --secret-string '{"uri":"neo4j+s://xxxxxxxx.databases.neo4j.io","username":"neo4j","password":"..."}'
   ```

2. **Bedrock.** In the Bedrock console for `eu-west-1`, check that Claude Haiku 5.5 and Titan Text Embeddings V2 are enabled for the account. The trial checks this too.

3. **Tools.** Docker running, Node.js, the AWS CDK CLI (`npm install -g aws-cdk`), and Python 3.12:

   ```bash
   cd infra
   python3 -m venv .venv && . .venv/bin/activate
   pip install -r requirements.txt
   cdk bootstrap aws://559845934392/eu-west-1   # once per account and region
   ```

4. **Frontend role.** `cdk.json` names the Amplify app's authenticated-user role (`frontend_role_arn`). If the Amplify backend has been recreated, update it. It's the role behind the Cognito identity pool's authenticated identities.

## Deploy

```bash
cd infra
cdk deploy
```

The output `DassieStack.ApiEndpoint` is the new API URL, ending in `/prod/`.

## Point the clients at it

Both clients hardcode the 2024 URL, `https://t6pwh7x1a9.execute-api.eu-west-1.amazonaws.com/prod`:

- `foureyes/workers/sw-navigation.tsx`: the `endpoint` passed to Amplify.
- `explore-react/src/main.tsx`: the `Dassie` REST endpoint.

Replace it with the new endpoint, without the trailing slash. explore-react's `amplify/backend.ts` grants the authenticated role access to the old API ID only. The new API's resource policy grants that access itself, so no change is needed there. Remove the old statement when the 2024 stack is gone.

## Check it

- Browse a few pages with the extension. Then look in the `NavlogBuffer` table: content navlogs should arrive within seconds.
- Wait for the next :17, or run `ingest` from the Lambda console with `{}` as the event. Its log ends with a summary: pages added, failed and left, and tokens used.
- Open explore-react. The dashboard shows the most mentioned entities until the first `build_communities` run, then communities.

## Tests

```bash
cd infra && pytest                     # synthesises the stack; needs Node.js, not Docker
cd ../dassie && pytest                 # capture, buffer, ingest, handlers
```

`dassie/tests/test_memory_neo4j.py` runs against a real Neo4j when `NEO4J_TEST_URI` is set. See the file for the `docker run` line.

## Not done yet

- **Langfuse tracing** of model calls (the 2024 backend had it).
- **Removing a page from a curated theme** (`DELETE /api/themes/{title}/related/{id}`) returns `501`. Curated themes find their pages by searching the graph for their title, so there's no stored link to remove.
- **Recurrent and sporadic themes** on a theme's page are empty lists.
- **Tighter Bedrock permissions.** `bedrock-mantle:CreateInference` is granted on all resources because the documentation gives no ARN format for it. Narrow it once the ARN of the Haiku model shows up in CloudTrail.
- **MCP** (phase 4).
