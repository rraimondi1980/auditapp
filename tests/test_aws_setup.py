"""scripts/aws_setup.py against fake AWS clients (no network)."""

import json

import pytest
from botocore.exceptions import ClientError

from scripts import aws_setup


def _err(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


class Fake:
    """Records every call. `raises` maps a method name to an error code it raises (once)."""

    def __init__(self, raises=None, returns=None):
        self.calls = []
        self.raises = dict(raises or {})
        self.returns = returns or {}

    def __getattr__(self, name):
        def call(**kw):
            self.calls.append((name, kw))
            if name in self.raises:
                raise _err(self.raises.pop(name))
            value = self.returns.get(name, {})
            return value(**kw) if callable(value) else value

        return call

    def called(self, name):
        return [kw for n, kw in self.calls if n == name]


def test_app_policy_only_reaches_its_bucket_and_textract():
    policy = aws_setup.app_policy("b1")
    files, textract = policy["Statement"]
    assert files["Resource"] == "arn:aws:s3:::b1/*"
    assert set(files["Action"]) == {"s3:PutObject", "s3:GetObject", "s3:DeleteObject"}
    assert set(textract["Action"]) == set(aws_setup.TEXTRACT_ACTIONS)
    assert all(a.startswith("textract:") for a in textract["Action"])


def test_bucket_is_private_encrypted_and_https_only():
    s3 = Fake()
    assert aws_setup.ensure_bucket(s3, "b1", "us-east-1") == "created"
    assert s3.called("create_bucket") == [{"Bucket": "b1"}]  # us-east-1 takes no location
    block = s3.called("put_public_access_block")[0]["PublicAccessBlockConfiguration"]
    assert all(block.values()) and len(block) == 4
    rule = s3.called("put_bucket_encryption")[0]["ServerSideEncryptionConfiguration"]["Rules"][0]
    assert rule["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
    deny = json.loads(s3.called("put_bucket_policy")[0]["Policy"])["Statement"][0]
    assert deny["Effect"] == "Deny" and deny["Condition"] == {
        "Bool": {"aws:SecureTransport": "false"}
    }


def test_bucket_outside_us_east_1_and_reuse():
    s3 = Fake(raises={"create_bucket": "BucketAlreadyOwnedByYou"})
    assert aws_setup.ensure_bucket(s3, "b1", "ca-central-1") == "reused"
    assert s3.called("create_bucket")[0]["CreateBucketConfiguration"] == {
        "LocationConstraint": "ca-central-1"
    }
    assert s3.called("put_public_access_block")  # still locked down when reused


def test_bucket_name_taken_by_someone_else_stops():
    with pytest.raises(SystemExit):
        aws_setup.ensure_bucket(
            Fake(raises={"create_bucket": "BucketAlreadyExists"}), "b", "us-east-1"
        )


def test_app_user_gets_a_key_once():
    iam = Fake(
        returns={
            "list_access_keys": {"AccessKeyMetadata": []},
            "create_access_key": {"AccessKey": {"AccessKeyId": "AKIA1", "SecretAccessKey": "s"}},
        }
    )
    assert aws_setup.ensure_app_user(iam, "invoice-app", "b1") == ("AKIA1", "s")
    doc = json.loads(iam.called("put_user_policy")[0]["PolicyDocument"])
    assert doc == aws_setup.app_policy("b1")

    again = Fake(
        raises={"create_user": "EntityAlreadyExists"},
        returns={"list_access_keys": {"AccessKeyMetadata": [{"AccessKeyId": "AKIA1"}]}},
    )
    assert aws_setup.ensure_app_user(again, "invoice-app", "b1") is None
    assert not again.called("create_access_key")
    assert again.called("put_user_policy")  # the policy is refreshed on every run


def test_new_key_refused_when_user_has_two():
    iam = Fake(returns={"list_access_keys": {"AccessKeyMetadata": [{}, {}]}})
    with pytest.raises(SystemExit):
        aws_setup.ensure_app_user(iam, "invoice-app", "b1", new_key=True)


def test_budget_alerts_by_email_and_is_reused():
    budgets = Fake()
    assert aws_setup.ensure_budget(budgets, "123", "me@example.com", 5) == "created"
    call = budgets.called("create_budget")[0]
    assert call["Budget"]["BudgetLimit"] == {"Amount": "5", "Unit": "USD"}
    subs = {n["Subscribers"][0]["Address"] for n in call["NotificationsWithSubscribers"]}
    assert subs == {"me@example.com"}
    dup = Fake(raises={"create_budget": "DuplicateRecordException"})
    assert aws_setup.ensure_budget(dup, "123", "me@example.com", 5) == "reused"


def test_ai_opt_out_creates_org_and_attaches_policy():
    orgs = Fake(
        raises={"describe_organization": "AWSOrganizationsNotInUseException"},
        returns={
            "list_roots": {"Roots": [{"Id": "r-1", "PolicyTypes": []}]},
            "create_policy": {"Policy": {"PolicySummary": {"Id": "p-1"}}},
        },
    )
    assert aws_setup.ensure_ai_opt_out(orgs).startswith("on")
    assert orgs.called("create_organization") == [{"FeatureSet": "ALL"}]
    assert orgs.called("enable_policy_type")[0]["PolicyType"] == "AISERVICES_OPT_OUT_POLICY"
    content = json.loads(orgs.called("create_policy")[0]["Content"])
    assert content["services"]["default"]["opt_out_policy"]["@@assign"] == "optOut"
    assert orgs.called("attach_policy") == [{"PolicyId": "p-1", "TargetId": "r-1"}]


def test_ai_opt_out_reports_instead_of_crashing_without_permission():
    orgs = Fake(raises={"describe_organization": "AccessDeniedException"})
    assert aws_setup.ensure_ai_opt_out(orgs).startswith("NOT DONE")


def test_budget_email_is_required():
    with pytest.raises(SystemExit):
        aws_setup.main([])
