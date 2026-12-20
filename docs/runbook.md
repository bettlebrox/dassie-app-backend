# Runbook: from the 2024 system to the 2026 backend

Step by step, in order. Commands assume macOS or Linux, the AWS CLI v2, and the AWS account `559845934392` in `eu-west-1`. Each part ends with a check.

| Part | What | Time |
|---|---|---|
| A | Close the 2024 security holes | 20 min |
| B | Stop paying for the 2024 stacks | 30 min |
| C | Run the phase 1 trial | 1 hour of setup, then a week of browsing |
| D | Deploy the phase 2 backend | 1 hour |
| E | Point the extension and web app at it | 30 min |

Parts A and B don't depend on anything else: do them first. Part D only makes sense if the trial says yes.

---

## A. Close the 2024 security holes

### A1. Revoke the OpenAI keys

The 2024 backend wrote its OpenAI key to CloudWatch Logs in plain text (`process_theme_graph.py`, since 20 November 2024). The new design doesn't use OpenAI.

1. Sign in at platform.openai.com, then go to **API keys**.
2. Revoke every key used by Dassie, including the one in Secrets Manager `dassie/prod/openaikey` and any key used by explore-react.
3. Delete the secret, which nothing will use again:

   ```bash
   aws secretsmanager delete-secret --region eu-west-1 --secret-id dassie/prod/openaikey --recovery-window-in-days 7
   ```

### A2. Check the web app's build for a key

explore-react's chatbot reads `VITE_OPENAI_API_KEY`. Vite copies `VITE_` variables into the public JavaScript bundle, so anyone could read it.

1. In the AWS console, open **Amplify**, then the app `d1tgde1goqkt1z`, then **Hosting**, then **Environment variables**.
2. If `VITE_OPENAI_API_KEY` is there, delete it and redeploy the branch. The key in it is covered by A1.

### A3. Delete the log group that holds the key

```bash
aws logs describe-log-groups --region eu-west-1 \
  --log-group-name-prefix /aws/lambda/DassieAppBackendStack \
  --query 'logGroups[].logGroupName' --output text | tr '\t' '\n' | grep -i processthemegraph
```

Delete the group it prints:

```bash
aws logs delete-log-group --region eu-west-1 --log-group-name '<name from above>'
```

**Check:** the first command prints nothing.

---

## B. Stop paying for the 2024 stacks

You chose to start fresh, so the 2024 data isn't needed. Deleting the stacks **permanently deletes** Aurora, Neptune and the old navlog table, unless they have their own snapshot or retain settings, and **stops the old API**. The extension can't save pages again until part D, but the trial in part C doesn't need the old API.

### B1. See what's running

```bash
aws cloudformation list-stacks --region eu-west-1 \
  --stack-status-filter CREATE_COMPLETE UPDATE_COMPLETE UPDATE_ROLLBACK_COMPLETE \
  --query 'StackSummaries[].StackName' --output text
aws rds describe-db-clusters --region eu-west-1 --query 'DBClusters[].[DBClusterIdentifier,Engine,Status]' --output table
aws neptune describe-db-clusters --region eu-west-1 --query 'DBClusters[].[DBClusterIdentifier,Status]' --output table
aws ec2 describe-instances --region eu-west-1 --filters Name=instance-state-name,Values=running \
  --query 'Reservations[].Instances[].[InstanceId,InstanceType,Tags[?Key==`Name`]|[0].Value]' --output table
aws rds describe-db-cluster-snapshots --region eu-west-1 --snapshot-type manual \
  --query 'DBClusterSnapshots[].[DBClusterSnapshotIdentifier,AllocatedStorage]' --output table
```

Also open **Billing**, then **Cost Explorer**. Group the last 3 months by service to see what the account costs now.

### B2. Delete the stacks

Delete them in this order, waiting for each to finish. Later stacks export values the earlier ones use:

```bash
for stack in DassiePermissionsStack DassieAppBackendStack- DassieInfraStack DassiePythonDependenciesStack; do
  aws cloudformation delete-stack --region eu-west-1 --stack-name "$stack"
  aws cloudformation wait stack-delete-complete --region eu-west-1 --stack-name "$stack"
done
```

If a delete fails, the console shows the stuck resource under the stack's **Events** tab. The usual causes:

- Deletion protection on the Aurora cluster: turn it off on the cluster, then retry.
- A non-empty S3 bucket: empty it, then retry.

If B1 still lists an Aurora or Neptune cluster after the stacks are gone, delete it in the RDS or Neptune console, without a final snapshot.

### B3. Clean up what remains

Re-run B1. Delete any manual snapshots you don't want. Also delete the leftover DynamoDB tables and S3 buckets with `navlog` or `dassie` in the name. Tables and buckets are often kept when a stack is deleted.

**Check:** in a few days, Cost Explorer shows Aurora, Neptune and EC2 at zero.

---

## C. Run the phase 1 trial

The trial runs on your machine. It reads a week of your browsing into Neo4j AuraDB Free with Graphiti, using Claude Haiku 4.5 and Titan embeddings on Bedrock. It answers two questions: is the graph worth keeping, and what does it cost?

### C1. Create the AuraDB Free instance

1. Sign up or sign in at console.neo4j.io.
2. Choose **New instance**, then **AuraDB Free**.
3. **Download the credentials file** when it's offered: the password is shown only once. Note the **Connection URI** (`neo4j+s://xxxxxxxx.databases.neo4j.io`).
4. Wait until the instance shows **Running**.

A Free instance is deleted after 30 days without use, so finish the trial within that time, or keep it in use.

### C2. Turn on the Bedrock models

1. In the AWS console, switch to **Europe (Ireland) eu-west-1** and open **Amazon Bedrock**.
2. Under **Model access** (or **Model catalog**), check that **Claude Haiku 4.5** and **Titan Text Embeddings V2** are available. Request access to any that aren't. (The Claude 5.x models are sold through AWS Marketplace, which this account can't use until its registration is fixed.)
3. Claude is called through the `eu.` cross-region inference profile, so any EU region works. Use the same region in C4 and D.

### C3. Get AWS credentials on your machine

Use whatever you normally use, for example:

```bash
aws sso login --profile dassie       # if you use IAM Identity Center
export AWS_PROFILE=dassie
aws sts get-caller-identity          # should print account 559845934392
```

The identity needs `bedrock:InvokeModel` on the Claude inference profile and on Titan Text Embeddings V2. An administrator role has both.

### C4. Install and configure the trial

```bash
git clone https://github.com/bettlebrox/dassie-app-backend.git
cd dassie-app-backend
git checkout claude/cool-davinci-ti327n
cd trial
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `trial/.env`:

```bash
NEO4J_URI=neo4j+s://xxxxxxxx.databases.neo4j.io   # from C1
NEO4J_USER=neo4j
NEO4J_PASSWORD=...                                # from C1
LLM_PROVIDER=bedrock
AWS_REGION=eu-west-1                              # or the region from C2
GROUP_ID=dassie-trial
```

Leave `LLM_MODEL`, the API keys and `EMBEDDING_MODEL` empty.

### C5. Check the setup

```bash
python check_setup.py
```

It makes one call to each service and costs a fraction of a cent. You should see:

```
Neo4j: OK (1)
Embeddings: OK (1024 dimensions)
Model (eu.anthropic.claude-haiku-4-5-20251001-v1:0): OK: {'topic': ...}
All good: run ingest.py.
```

If a line fails:

| Failure | Fix |
|---|---|
| Neo4j: `ServiceUnavailable` or `AuthError` | Check the URI and password, and that the instance is running |
| Embeddings or Model: `UnrecognizedClientException`, `ExpiredToken` or `401` | Your AWS credentials: repeat C3 |
| `AccessDenied` | The model isn't enabled (C2), or your identity lacks the permissions in C3 |
| Model: `400` mentioning `tool_choice` | The model refuses Graphiti's forced tool call (Opus 5.5 and Sonnet 5.5 do). Pin `LLM_MODEL` to Haiku 4.5, Sonnet 4.6 or Opus 4.6 |

### C6. Capture a week of browsing

You need the foureyes extension to send pages to your machine instead of the old API.

1. **Start the capture server** in a terminal you leave open:

   ```bash
   cd dassie-app-backend/trial && . .venv/bin/activate
   python capture_server.py
   ```

   It listens on `http://127.0.0.1:3000` and appends pages to `trial/navlogs.jsonl`.

2. **Get the extension's Amplify config.** foureyes imports `workers/amplify_outputs.json`, which isn't in git. Generate it from the Amplify app (the extension's sign-in uses it). Run this in explore-react, which has the Amplify CLI as a dependency, with the foureyes checkout next to it:

   ```bash
   cd explore-react
   npm install
   npx ampx generate outputs --app-id d1tgde1goqkt1z --branch main --out-dir ../foureyes/workers
   ```

   If you still have the file from 2024, copying it to `foureyes/workers/` works too.

3. **Point the extension at the capture server.** In `foureyes/workers/sw-navigation.tsx`, around line 51, change:

   ```ts
   endpoint: "https://t6pwh7x1a9.execute-api.eu-west-1.amazonaws.com/prod", //'http://localhost:3000',//
   ```

   to:

   ```ts
   endpoint: "http://localhost:3000",
   ```

4. **Build and load it:**

   ```bash
   npm install
   npm run build
   ```

   In Chrome, open `chrome://extensions`, turn on **Developer mode**, then **Load unpacked** and choose `foureyes/dist`. If the extension is already loaded, click its reload button.

5. **Sign in** through the extension's side panel. It only sends pages when you're signed in.

6. **Check:** open a long article, wait a few seconds, then run:

   ```bash
   wc -l trial/navlogs.jsonl
   ```

   The count should go up. If it doesn't, open the extension's service worker console from `chrome://extensions` (**Inspect views: service worker**) and look for errors.

7. **Browse normally for about a week**, with the capture server running whenever Chrome is open.

### C7. Ingest and report

Look at what will be ingested, without calling any model:

```bash
python ingest.py navlogs.jsonl --dry-run | head -40
```

Try 20 pages first and look at the cost:

```bash
python ingest.py navlogs.jsonl --limit 20
python report.py --input-price <$ per 1M input tokens> --output-price <$ per 1M output tokens> --graph
```

Use Claude Haiku 4.5's prices on the Bedrock pricing page for your region. If the numbers look sensible, ingest the rest. It's resumable: stop it with Ctrl+C and run it again to carry on.

```bash
python ingest.py navlogs.jsonl
python report.py --input-price ... --output-price ... --graph --communities \
  --search "something I read this week" --search "another thing"
```

Also look at the graph in the Aura console's **Explore** or **Query** tab:

```cypher
MATCH (e:Entity {group_id: 'dassie-trial'})<-[:MENTIONS]-(p:Episodic)
RETURN e, p LIMIT 200
```

### C8. Decide

Answer the go/no-go questions in [trial/README.md](../trial/README.md): entities, deduplication, facts, themes, search, cost and capacity. Send me the `report.py` output and your answers. If it's a no, we change the extraction instructions, the entity types or the model, and run it again under a new `GROUP_ID`.

---

## D. Deploy the phase 2 backend

Only after the trial says yes. Details are in [infra/README.md](../infra/README.md).

### D1. Tools

- **Docker:** Docker Desktop, or another engine, running. CDK builds the Lambda image locally.
- **Node.js:** 20 or later, plus the CDK CLI:

  ```bash
  npm install -g aws-cdk
  ```

- **Python:** 3.12.

### D2. Store the Neo4j connection in Secrets Manager

You can use the trial's instance (the real graph will use `GROUP_ID=dassie`, separate from the trial's data) or a new one. Run this with your values, ideally with shell history off (`set +o history` in bash):

```bash
aws secretsmanager create-secret --region eu-west-1 --name dassie/neo4j \
  --secret-string '{"uri":"neo4j+s://xxxxxxxx.databases.neo4j.io","username":"neo4j","password":"..."}'
```

### D3. Bootstrap CDK (once per account and region)

```bash
cd dassie-app-backend/infra
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cdk bootstrap aws://559845934392/eu-west-1
```

### D4. Check the frontend role

`infra/cdk.json` sets `frontend_role_arn` to the Amplify app's signed-in user role: `amplify-d1tgde1goqkt1z-ma-amplifyAuthauthenticatedU-y3rmjhCgkLMl`. Confirm it still exists:

```bash
aws iam get-role --role-name amplify-d1tgde1goqkt1z-ma-amplifyAuthauthenticatedU-y3rmjhCgkLMl --query Role.Arn
```

If it doesn't, find the current one (IAM, **Roles**, search for `authenticatedU`) and update `cdk.json`.

### D5. Deploy

```bash
pytest          # synthesises the stack and checks it; takes seconds
cdk deploy
```

`cdk deploy` shows the IAM changes and asks for confirmation. The first deploy builds and uploads the image, which takes about 5 to 10 minutes. Note the output:

```
DassieStack.ApiEndpoint = https://abcd1234.execute-api.eu-west-1.amazonaws.com/prod/
```

### D6. Check the backend

1. **Run ingest once by hand.** In the Lambda console, open the function whose name contains `ingest`, choose **Test**, use `{}` as the event, and run it. With an empty buffer it returns `pages_added: 0` within a few seconds. That proves the image, the secret and Neo4j work.
2. **Watch the logs:**

   ```bash
   aws logs tail --region eu-west-1 --follow \
     $(aws logs describe-log-groups --region eu-west-1 --query 'logGroups[?contains(logGroupName,`ingest`)].logGroupName' --output text)
   ```

---

## E. Point the extension and the web app at the new API

Use the endpoint from D5 **without the trailing slash**.

### E1. Extension (foureyes)

In `foureyes/workers/sw-navigation.tsx`, set:

```ts
endpoint: "https://abcd1234.execute-api.eu-west-1.amazonaws.com/prod",
```

Then rebuild and reload (C6 step 4). Stop the capture server.

**Check:** browse a long article, then look in DynamoDB for the table whose name contains `NavlogBuffer`, under **Explore items**. A `content` item should appear. It disappears after the next hourly run at :17, once it's in the graph.

### E2. Web app (explore-react)

In `explore-react/src/main.tsx`, set the `Dassie` endpoint:

```ts
endpoint: import.meta.env.DEV
  ? 'http://127.0.0.1:3000'
  : 'https://abcd1234.execute-api.eu-west-1.amazonaws.com/prod',
```

Commit and push to the branch Amplify builds from (`main`). Amplify redeploys automatically.

**Check:** open the app and sign in.

- **Dashboard:** shows themes. Before the first daily community run (03:41 UTC), these are your most mentioned entities.
- **Search:** finds pages and themes.
- **A theme's page:** shows its pages.
- **The graph view:** shows entities and pages.
- **Adding a theme:** works. **Removing a page from a theme:** returns an error, which is expected because it isn't built yet.

### E3. Tidy up

In `explore-react/amplify/backend.ts`, the policy statement for the old API ID `t6pwh7x1a9` is no longer needed. The new API grants access itself.

---

## Costs to expect

| Item | Expected |
|---|---|
| AuraDB Free | $0 up to 200,000 nodes and 400,000 relationships |
| Lambda, DynamoDB, API Gateway, Secrets Manager | Pennies, plus $0.40 a month for the secret |
| ECR | The Lambda image (about 1 GB), cents a month |
| Bedrock | The main cost: a few Claude calls and embeddings per page. `report.py` in C7 gives your real cost per 30 days |

## When something goes wrong

| Symptom | Where to look |
|---|---|
| Extension saves nothing | Service worker console in `chrome://extensions`. Check that you're signed in and the endpoint is right |
| `403` from the API | The frontend role in `cdk.json` (D4) doesn't match the role your signed-in user gets |
| Buffer fills but never empties | `ingest` logs: Neo4j secret, Bedrock access, or AuraDB paused or deleted after 30 days idle |
| Pages vanish without appearing in the graph | Each page gets 3 attempts. The `ingest` logs list failed URLs and the errors |
| Themes never change | The `build_communities` logs, daily at 03:41 UTC |
