"""Single source of truth for which AWS services backend/ actually calls via boto3.

Shared between backend.spec (which uses this to filter botocore's bundled
per-service data down to only what's needed -- see backend.spec's own
comment for why that filtering exists at all) and check_boto_services.py
(which verifies this list hasn't drifted from backend/'s actual
boto3.client(...)/boto3.resource(...) call sites). Keeping one list instead
of two copies is what makes that check meaningful: previously backend.spec
just had this set inlined, so a mismatch between the list and reality could
only be caught by someone noticing an obscure UnknownServiceError at
runtime in the frozen exe (nestfeather-advanced#71).
"""

NEEDED_BOTO_SERVICES = {
    "ce",
    "lambda",
    "logs",
    "s3",
    "ses",
    "sns",
    "ssm",
    "dynamodb",
    # Not itself called directly anywhere in backend/ -- boto3's default
    # credential resolution chain (AssumeRole, etc.) uses it implicitly for
    # any client above, so it must stay allowlisted even though
    # check_boto_services.py's grep-based scan will never find a
    # boto3.client("sts") call site to justify it.
    "sts",
}
