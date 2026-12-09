"""Set up the AWS side of the app in one go. Safe to re-run: it reuses what already exists.

Run it in AWS CloudShell (the terminal icon at the top of the AWS console). CloudShell is already
signed in as you and has Python and boto3, so nothing needs installing:

    1. In CloudShell: Actions > Upload file > pick this file (scripts/aws_setup.py).
    2. python3 aws_setup.py --budget-email you@example.com

It creates or reuses:
  - A private S3 bucket for invoice files: public access blocked, encrypted at rest, HTTPS only.
  - An IAM user for the app that can only read/write/delete files in that bucket and call the three
    Textract expense APIs. The app never uses your own login.
  - An access key for that user (printed once; only when the user has no key yet, or --new-key).
  - A monthly cost budget that emails you at 80% of the limit and when the forecast goes over it.
  - An AI services opt-out policy, so AWS does not use invoice content processed by Textract to
    improve its own services (the privacy policy says we opted out). This uses AWS Organizations;
    the script turns Organizations on for your account if it is off.

Then it prints the values to paste into Render (invoicedrift-secrets) and your local .env.
This file only needs boto3; it does not import the app.
"""

import argparse
import json
import secrets
import sys

try:
    from botocore.exceptions import ClientError
except ImportError:  # pragma: no cover - CloudShell and the app venv both have botocore
    sys.exit("This script needs boto3. Run it in AWS CloudShell or the app's virtualenv.")

DEFAULT_REGION = "us-east-1"
DEFAULT_USER = "invoice-app"
POLICY_NAME = "invoice-app-access"
OPT_OUT_POLICY_NAME = "ai-services-opt-out"
TEXTRACT_ACTIONS = [
    "textract:AnalyzeExpense",
    "textract:StartExpenseAnalysis",
    "textract:GetExpenseAnalysis",
]


def _code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


def default_bucket_name() -> str:
    # Bucket names are global across all of AWS, so add a random suffix. Nothing customer-facing.
    return f"invoice-uploads-{secrets.token_hex(4)}"


def app_policy(bucket: str) -> dict:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "InvoiceFiles",
                "Effect": "Allow",
                "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
                "Resource": f"arn:aws:s3:::{bucket}/*",
            },
            {"Sid": "ReadInvoices", "Effect": "Allow", "Action": TEXTRACT_ACTIONS, "Resource": "*"},
        ],
    }


def https_only_policy(bucket: str) -> dict:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "HttpsOnly",
                "Effect": "Deny",
                "Principal": "*",
                "Action": "s3:*",
                "Resource": [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"],
                "Condition": {"Bool": {"aws:SecureTransport": "false"}},
            }
        ],
    }


def ensure_bucket(s3, bucket: str, region: str) -> str:
    """Create the bucket (or reuse one you own) and lock it down. Returns 'created' or 'reused'."""
    state = "created"
    try:
        if region == "us-east-1":
            s3.create_bucket(Bucket=bucket)
        else:
            s3.create_bucket(
                Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": region}
            )
    except ClientError as exc:
        if _code(exc) == "BucketAlreadyOwnedByYou":
            state = "reused"
        elif _code(exc) == "BucketAlreadyExists":
            raise SystemExit(
                f"The bucket name {bucket!r} is taken by another AWS account. "
                "Run again without --bucket (a random name is picked) or choose another name."
            ) from exc
        else:
            raise
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    s3.put_bucket_policy(Bucket=bucket, Policy=json.dumps(https_only_policy(bucket)))
    return state


def ensure_app_user(iam, user: str, bucket: str, new_key: bool = False) -> tuple[str, str] | None:
    """Create the app's IAM user with only the access it needs. Returns (key id, secret) when a
    new access key was made, or None when the user already has one and --new-key wasn't given."""
    try:
        iam.create_user(UserName=user, Tags=[{"Key": "purpose", "Value": "invoice-app"}])
    except ClientError as exc:
        if _code(exc) != "EntityAlreadyExists":
            raise
    iam.put_user_policy(
        UserName=user, PolicyName=POLICY_NAME, PolicyDocument=json.dumps(app_policy(bucket))
    )
    existing = iam.list_access_keys(UserName=user)["AccessKeyMetadata"]
    if existing and not new_key:
        return None
    if len(existing) >= 2:
        raise SystemExit(
            f"{user} already has 2 access keys (the AWS maximum). Delete an unused one in "
            "IAM > Users > Security credentials, then run again with --new-key."
        )
    key = iam.create_access_key(UserName=user)["AccessKey"]
    return key["AccessKeyId"], key["SecretAccessKey"]


def ensure_budget(budgets, account_id: str, email: str, usd: int) -> str:
    notifications = [
        {
            "Notification": {
                "NotificationType": kind,
                "ComparisonOperator": "GREATER_THAN",
                "Threshold": threshold,
                "ThresholdType": "PERCENTAGE",
            },
            "Subscribers": [{"SubscriptionType": "EMAIL", "Address": email}],
        }
        for kind, threshold in (("ACTUAL", 80.0), ("FORECASTED", 100.0))
    ]
    try:
        budgets.create_budget(
            AccountId=account_id,
            Budget={
                "BudgetName": "invoice-app-monthly",
                "BudgetLimit": {"Amount": str(usd), "Unit": "USD"},
                "TimeUnit": "MONTHLY",
                "BudgetType": "COST",
            },
            NotificationsWithSubscribers=notifications,
        )
    except ClientError as exc:
        if _code(exc) == "DuplicateRecordException":
            return "reused"
        raise
    return "created"


def ensure_ai_opt_out(orgs) -> str:
    """Attach an AI services opt-out policy to the organization root (creating the organization
    if needed). Returns a short status line; never raises for permission problems."""
    try:
        try:
            orgs.describe_organization()
        except ClientError as exc:
            if _code(exc) != "AWSOrganizationsNotInUseException":
                raise
            orgs.create_organization(FeatureSet="ALL")
        root = orgs.list_roots()["Roots"][0]
        enabled = {p["Type"] for p in root.get("PolicyTypes", []) if p.get("Status") == "ENABLED"}
        if "AISERVICES_OPT_OUT_POLICY" not in enabled:
            orgs.enable_policy_type(RootId=root["Id"], PolicyType="AISERVICES_OPT_OUT_POLICY")
        content = json.dumps({"services": {"default": {"opt_out_policy": {"@@assign": "optOut"}}}})
        try:
            policy_id = orgs.create_policy(
                Name=OPT_OUT_POLICY_NAME,
                Description="Do not let AWS AI services store or use our content to improve them.",
                Type="AISERVICES_OPT_OUT_POLICY",
                Content=content,
            )["Policy"]["PolicySummary"]["Id"]
        except ClientError as exc:
            if _code(exc) != "DuplicatePolicyException":
                raise
            listed = orgs.list_policies(Filter="AISERVICES_OPT_OUT_POLICY")["Policies"]
            policy_id = next(p["Id"] for p in listed if p["Name"] == OPT_OUT_POLICY_NAME)
        try:
            orgs.attach_policy(PolicyId=policy_id, TargetId=root["Id"])
        except ClientError as exc:
            if _code(exc) != "DuplicatePolicyAttachmentException":
                raise
        return "on (AWS will not use Textract content to improve its services)"
    except ClientError as exc:
        return (
            f"NOT DONE ({_code(exc) or exc}). Do it by hand before launch: AWS Organizations > "
            "Policies > AI services opt-out policies, opt out of all services, attach to Root."
        )


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Create the app's AWS resources.")
    parser.add_argument("--budget-email", help="Where AWS sends cost alerts (required)")
    parser.add_argument("--budget-usd", type=int, default=5, help="Monthly budget (default 5)")
    parser.add_argument("--bucket", help="S3 bucket name (default: invoice-uploads-<random>)")
    parser.add_argument("--region", default=DEFAULT_REGION)
    parser.add_argument("--user", default=DEFAULT_USER, help="IAM user name for the app")
    parser.add_argument("--new-key", action="store_true", help="Make a new access key")
    parser.add_argument("--skip-ai-opt-out", action="store_true")
    args = parser.parse_args(argv)
    if not args.budget_email:
        parser.error("--budget-email is required (the address AWS emails cost alerts to)")

    import boto3

    bucket = args.bucket or default_bucket_name()
    account = boto3.client("sts").get_caller_identity()["Account"]
    print(f"AWS account {account}, region {args.region}")

    s3_state = ensure_bucket(boto3.client("s3", region_name=args.region), bucket, args.region)
    print(f"- S3 bucket {bucket}: {s3_state}, private, encrypted, HTTPS only")
    keys = ensure_app_user(boto3.client("iam"), args.user, bucket, new_key=args.new_key)
    print(f"- IAM user {args.user}: access limited to {bucket} and Textract expense analysis")
    b = ensure_budget(boto3.client("budgets"), account, args.budget_email, args.budget_usd)
    print(f"- Budget ${args.budget_usd}/month alerting {args.budget_email}: {b}")
    if args.skip_ai_opt_out:
        print("- AI services opt-out: skipped (--skip-ai-opt-out). Set it up before launch.")
    else:
        print(f"- AI services opt-out: {ensure_ai_opt_out(boto3.client('organizations'))}")

    print("\nPaste these into Render (Environment Groups > invoicedrift-secrets) and your .env:")
    if keys:
        print(f"  AWS_ACCESS_KEY_ID={keys[0]}")
        print(f"  AWS_SECRET_ACCESS_KEY={keys[1]}")
        print("  (AWS shows the secret key only now. Don't share it or commit it.)")
    else:
        print(
            "  AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY: unchanged (the user already has a key). "
            "Run again with --new-key if you lost it."
        )
    print(f"  AWS_REGION={args.region}")
    print(f"  S3_BUCKET={bucket}")


if __name__ == "__main__":
    main()
