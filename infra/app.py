#!/usr/bin/env python3
"""CDK app for the 2026 Dassie backend. Deploy from this directory: cdk deploy.

Context (cdk.json, or -c key=value):
    account, region        where to deploy (default: the CLI's account, eu-west-1)
    frontend_role_arn      the Amplify app's authenticated-user role, allowed to call the API
    neo4j_secret_name      Secrets Manager secret holding the AuraDB connection
    llm_model              optional Bedrock model id; Haiku 5.5 by default
"""

import os

import aws_cdk as cdk
from dassie_stack import DassieStack

app = cdk.App()
ctx = app.node.try_get_context
DassieStack(
    app,
    "DassieStack",
    frontend_role_arn=ctx("frontend_role_arn"),
    neo4j_secret_name=ctx("neo4j_secret_name") or "dassie/neo4j",
    llm_model=ctx("llm_model") or "",
    env=cdk.Environment(
        account=ctx("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=ctx("region") or "eu-west-1",
    ),
)
app.synth()
