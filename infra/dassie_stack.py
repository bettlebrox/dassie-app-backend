"""The 2026 Dassie backend: no VPC, no databases in AWS.

API Gateway (IAM auth, Cognito identities from the Amplify app) -> Lambdas.
Captured pages wait in a DynamoDB buffer; an hourly Lambda moves them into the
Neo4j memory graph (AuraDB) with Graphiti, using Claude and Titan embeddings on
Bedrock. Every Lambda runs from one container image.
"""

from __future__ import annotations

import json
from pathlib import Path

from aws_cdk import CfnOutput, Duration, IgnoreMode, RemovalPolicy, Stack
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

REPO_ROOT = Path(__file__).resolve().parent.parent
TITAN_EMBEDDINGS = "amazon.titan-embed-text-v2:0"
LOG_RETENTION = logs.RetentionDays.ONE_MONTH

# Read API: one Lambda per route, as in 2024, so explore-react needs no changes.
API_FUNCTIONS = ("search", "get_themes", "get_theme_graph", "add_theme", "del_theme", "del_related", "get_articles")


class DassieStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        frontend_role_arn: str,
        neo4j_secret_name: str = "dassie/neo4j",
        group_id: str = "dassie",
        llm_model: str = "",
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.table = dynamodb.Table(
            self,
            "NavlogBuffer",
            partition_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            removal_policy=RemovalPolicy.DESTROY,  # a buffer: emptied by every ingest run
        )
        self.table.add_global_secondary_index(
            index_name="type-index",
            partition_key=dynamodb.Attribute(name="type", type=dynamodb.AttributeType.STRING),
        )

        # Created by hand (see infra/README.md) so the password never passes through CDK.
        neo4j_secret = secretsmanager.Secret.from_secret_name_v2(self, "Neo4jSecret", neo4j_secret_name)

        graph_env = {
            "NAVLOG_TABLE": self.table.table_name,
            "NEO4J_SECRET_ARN": neo4j_secret.secret_arn,
            "GROUP_ID": group_id,
            "LLM_PROVIDER": "bedrock",
            "GRAPHITI_TELEMETRY_ENABLED": "false",
        }
        if llm_model:
            graph_env["LLM_MODEL"] = llm_model

        def function(name: str, *, memory: int, timeout: Duration, env: dict, retries: int | None = None):
            return lambda_.DockerImageFunction(
                self,
                name,
                code=lambda_.DockerImageCode.from_image_asset(
                    str(REPO_ROOT),
                    file="infra/lambda.Dockerfile",
                    cmd=[f"dassie.handlers.{name}"],
                    platform=ecr_assets.Platform.LINUX_AMD64,
                    exclude=[
                        "*",
                        "!dassie",
                        "!infra/lambda.Dockerfile",
                        "dassie/tests",
                        "**/__pycache__",
                        "**/.pytest_cache",
                        "**/.ruff_cache",
                    ],
                    ignore_mode=IgnoreMode.DOCKER,
                ),
                architecture=lambda_.Architecture.X86_64,
                memory_size=memory,
                timeout=timeout,
                environment=env,
                log_group=logs.LogGroup(self, f"{name}-logs", retention=LOG_RETENTION),
                retry_attempts=retries,
            )

        # ---------------------------------------------------------------- capture
        self.add_navlog = function(
            "add_navlog", memory=256, timeout=Duration.seconds(10), env={"NAVLOG_TABLE": self.table.table_name}
        )
        self.table.grant_write_data(self.add_navlog)

        # ---------------------------------------------------------------- memory graph
        graph_functions: list[lambda_.Function] = []
        # No retries: a timed-out run's pages are still in the buffer for the next hour.
        self.ingest = function("ingest", memory=1024, timeout=Duration.minutes(15), env=graph_env, retries=0)
        self.table.grant_read_write_data(self.ingest)
        self.build_communities = function(
            "build_communities", memory=1024, timeout=Duration.minutes(15), env=graph_env, retries=0
        )
        graph_functions += [self.ingest, self.build_communities]

        self.api_functions = {
            name: function(name, memory=1024, timeout=Duration.seconds(29), env=graph_env) for name in API_FUNCTIONS
        }
        graph_functions += list(self.api_functions.values())

        bedrock_policy = [
            # Claude or Nova through an EU cross-region inference profile: the call names the
            # profile, and Bedrock routes it to the model in any EU region.
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=[
                    f"arn:{self.partition}:bedrock:{self.region}:{self.account}:inference-profile/eu.anthropic.claude-*",
                    f"arn:{self.partition}:bedrock:*::foundation-model/anthropic.claude-*",
                    # Amazon Nova, if LLM_MODEL names it (see trial/compare.py)
                    f"arn:{self.partition}:bedrock:{self.region}:{self.account}:inference-profile/eu.amazon.nova-*",
                    f"arn:{self.partition}:bedrock:*::foundation-model/amazon.nova-*",
                ],
            ),
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=[f"arn:{self.partition}:bedrock:{self.region}::foundation-model/{TITAN_EMBEDDINGS}"],
            ),
        ]
        for fn in graph_functions:
            neo4j_secret.grant_read(fn)
            for statement in bedrock_policy:
                fn.add_to_role_policy(statement)

        events.Rule(
            self,
            "IngestHourly",
            schedule=events.Schedule.cron(minute="17"),
            targets=[targets.LambdaFunction(self.ingest, retry_attempts=0)],
        )
        events.Rule(
            self,
            "CommunitiesDaily",
            schedule=events.Schedule.cron(minute="41", hour="3"),
            targets=[targets.LambdaFunction(self.build_communities, retry_attempts=0)],
        )

        # ---------------------------------------------------------------- API
        self.api = self._api(frontend_role_arn)
        CfnOutput(self, "ApiEndpoint", value=self.api.url)
        CfnOutput(self, "NavlogTable", value=self.table.table_name)

    def _api(self, frontend_role_arn: str) -> apigateway.RestApi:
        policy = iam.PolicyDocument(
            statements=[
                # The Amplify app's signed-in users (Cognito identity pool, authenticated role).
                iam.PolicyStatement(
                    actions=["execute-api:Invoke"],
                    principals=[iam.ArnPrincipal(frontend_role_arn)],
                    resources=["execute-api:/*"],
                ),
                # CORS preflight carries no credentials.
                iam.PolicyStatement(
                    actions=["execute-api:Invoke"],
                    principals=[iam.AnyPrincipal()],
                    resources=["execute-api:/*/OPTIONS/*"],
                ),
            ]
        )
        access_logs = logs.LogGroup(self, "ApiAccessLogs", retention=LOG_RETENTION)
        cors = apigateway.CorsOptions(
            allow_origins=apigateway.Cors.ALL_ORIGINS, allow_methods=apigateway.Cors.ALL_METHODS
        )
        api = apigateway.RestApi(
            self,
            "DassieApi",
            policy=policy,
            default_cors_preflight_options=cors,
            default_method_options=apigateway.MethodOptions(authorization_type=apigateway.AuthorizationType.IAM),
            deploy_options=apigateway.StageOptions(
                stage_name="prod",
                throttling_rate_limit=20,
                throttling_burst_limit=40,
                access_log_destination=apigateway.LogGroupLogDestination(access_logs),
                access_log_format=apigateway.AccessLogFormat.custom(
                    json.dumps(
                        {
                            "request_id": apigateway.AccessLogField.context_request_id(),
                            "caller": apigateway.AccessLogField.context_identity_caller(),
                            "method": apigateway.AccessLogField.context_http_method(),
                            "path": apigateway.AccessLogField.context_path(),
                            "status": apigateway.AccessLogField.context_status(),
                        }
                    )
                ),
            ),
        )

        def route(resource: apigateway.IResource, method: str, fn: lambda_.IFunction) -> None:
            resource.add_method(method, apigateway.LambdaIntegration(fn))

        root = api.root.add_resource("api")
        route(root.add_resource("navlogs"), "POST", self.add_navlog)
        route(root.add_resource("articles"), "GET", self.api_functions["get_articles"])
        search = root.add_resource("search")
        route(search, "GET", self.api_functions["search"])
        route(search.add_resource("{query}"), "GET", self.api_functions["search"])
        themes = root.add_resource("themes")
        route(themes, "GET", self.api_functions["get_themes"])
        route(themes, "POST", self.api_functions["add_theme"])
        theme = themes.add_resource("{title}")
        route(theme, "GET", self.api_functions["get_themes"])
        route(theme, "DELETE", self.api_functions["del_theme"])
        route(theme.add_resource("graph"), "GET", self.api_functions["get_theme_graph"])
        route(theme.add_resource("related").add_resource("{article_id}"), "DELETE", self.api_functions["del_related"])
        return api
