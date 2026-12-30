"""
What the tests need in AWS: one bucket, one Lambda, and a role that lets this
repo's GitHub Actions update and invoke that Lambda. Deployed by hand, never by
CI. See README.md.
"""

import aws_cdk as cdk
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3

NAME = "django-sqlite-object-storage-test"
GITHUB = "token.actions.githubusercontent.com"
# The environment is where the approval rule lives, so trust only that. A
# workflow without it, or from a fork, can't assume the role.
SUBJECT = "repo:lukewiwa/django_sqlite_object_storage:environment:aws-test"


class TestStack(cdk.Stack):
    def __init__(self, scope, id, **kwargs):
        super().__init__(scope, id, **kwargs)
        bucket = self.bucket()
        function = self.function(bucket)
        role = self.github_role(function)
        if email := self.node.try_get_context("budget_email"):
            self.budget(email)
        cdk.CfnOutput(self, "GitHubRoleArn", value=role.role_arn)

    def bucket(self):
        return s3.Bucket(
            self,
            "Bucket",
            versioned=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            removal_policy=cdk.RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            lifecycle_rules=[
                s3.LifecycleRule(
                    expiration=cdk.Duration.days(1),
                    noncurrent_version_expiration=cdk.Duration.days(1),
                    abort_incomplete_multipart_upload_after=cdk.Duration.days(1),
                ),
                s3.LifecycleRule(expired_object_delete_marker=True),
            ],
        )

    def function(self, bucket):
        log_group = logs.LogGroup(
            self,
            "Logs",
            log_group_name=f"/aws/lambda/{NAME}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        role = iam.Role(
            self,
            "FunctionRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        )
        log_group.grant_write(role)
        # The policy from the main README, spelled out rather than using
        # grant_read_write() so that the tests prove it's enough.
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"],
                resources=[bucket.arn_for_objects("runs/*")],
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["s3:ListBucket", "s3:ListBucketVersions"],
                resources=[bucket.bucket_arn],
            )
        )

        # New accounts can have too low a limit to reserve any. Pass 0 to skip.
        concurrency = self.node.try_get_context("reserved_concurrency")
        concurrency = 5 if concurrency is None else int(concurrency) or None
        return lambda_.Function(
            self,
            "Function",
            function_name=NAME,
            role=role,
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            # The tests upload the real code.
            code=lambda_.Code.from_inline("def handler(event, context): ..."),
            environment={"BUCKET": bucket.bucket_name},
            memory_size=512,
            timeout=cdk.Duration.seconds(30),
            reserved_concurrent_executions=concurrency,
            log_group=log_group,
        )

    def github_role(self, function):
        # An account can only have one provider per URL.
        if self.node.try_get_context("oidc_provider") == "existing":
            provider_arn = f"arn:aws:iam::{self.account}:oidc-provider/{GITHUB}"
        else:
            provider_arn = iam.CfnOIDCProvider(
                self,
                "GitHub",
                url=f"https://{GITHUB}",
                client_id_list=["sts.amazonaws.com"],
            ).attr_arn
        role = iam.Role(
            self,
            "GitHubRole",
            max_session_duration=cdk.Duration.hours(1),
            assumed_by=iam.WebIdentityPrincipal(
                provider_arn,
                {
                    "StringEquals": {
                        f"{GITHUB}:aud": "sts.amazonaws.com",
                        f"{GITHUB}:sub": SUBJECT,
                    }
                },
            ),
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=[
                    "lambda:GetFunction",
                    "lambda:InvokeFunction",
                    "lambda:UpdateFunctionCode",
                ],
                resources=[function.function_arn],
            )
        )
        return role

    def budget(self, email):
        """Emails when the whole account's spend for the month passes $5."""
        budgets.CfnBudget(
            self,
            "Budget",
            budget={
                "budgetType": "COST",
                "timeUnit": "MONTHLY",
                "budgetLimit": {"amount": 5, "unit": "USD"},
            },
            notifications_with_subscribers=[
                {
                    "notification": {
                        "notificationType": "ACTUAL",
                        "comparisonOperator": "GREATER_THAN",
                        "threshold": 100,
                    },
                    "subscribers": [{"subscriptionType": "EMAIL", "address": email}],
                }
            ],
        )


app = cdk.App()
TestStack(app, NAME)
app.synth()
