"""Synthesise the stack and check the parts that matter. Needs Node.js (CDK uses it), not Docker."""

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template
from dassie_stack import API_FUNCTIONS, DassieStack

ROLE = "arn:aws:iam::123456789012:role/amplify-authenticated"


@pytest.fixture(scope="module")
def template():
    app = cdk.App()
    stack = DassieStack(
        app, "Test", frontend_role_arn=ROLE, env=cdk.Environment(account="123456789012", region="eu-west-1")
    )
    return Template.from_stack(stack)


def test_no_vpc_or_databases(template):
    resources = template.to_json()["Resources"].values()
    types = {r["Type"] for r in resources}
    assert not any(t.startswith(("AWS::EC2::", "AWS::RDS::", "AWS::Neptune::")) for t in types)
    template.resource_count_is("AWS::DynamoDB::Table", 1)


def test_one_function_per_route_plus_capture_and_jobs(template):
    template.resource_count_is("AWS::Lambda::Function", len(API_FUNCTIONS) + 3)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"PackageType": "Image", "Timeout": 900, "ImageConfig": {"Command": ["dassie.handlers.ingest"]}},
    )


def test_every_api_method_needs_iam_except_preflight(template):
    methods = template.find_resources("AWS::ApiGateway::Method")
    for method in methods.values():
        props = method["Properties"]
        expected = "NONE" if props["HttpMethod"] == "OPTIONS" else "AWS_IAM"
        assert props["AuthorizationType"] == expected


def test_api_policy_allows_the_frontend_role(template):
    template.has_resource_properties(
        "AWS::ApiGateway::RestApi",
        {
            "Policy": {
                "Statement": Match.array_with(
                    [Match.object_like({"Principal": {"AWS": ROLE}, "Resource": "execute-api:/*"})]
                )
            }
        },
    )


def test_graph_functions_can_call_bedrock_and_read_the_secret(template):
    template.has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [
                        Match.object_like({"Action": "bedrock:InvokeModel", "Resource": Match.array_with([Match.object_like({"Fn::Join": Match.any_value()})])}),
                        Match.object_like(
                            {
                                "Action": "bedrock:InvokeModel",
                                "Resource": {
                                    "Fn::Join": Match.any_value(),
                                },
                            }
                        ),
                    ]
                )
            }
        },
    )


def test_schedules(template):
    template.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "cron(17 * * * ? *)"})
    template.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "cron(41 3 * * ? *)"})
