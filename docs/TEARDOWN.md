# Removing the billing export

Everything `docs/SETUP.md` creates, and how to remove it. Nothing else in the
account is modified.

Substitute your own account id for `ACCOUNT_ID` and your own profile for
`default` throughout.

## What exists

| Resource | Identifier | Account |
|---|---|---|
| S3 bucket | `cloudlens-cur-ACCOUNT_ID` | ACCOUNT_ID |
| Bucket policy | allows `billingreports.amazonaws.com` and `bcm-data-exports.amazonaws.com` to write, scoped to this account | |
| Public access block | all four settings on | |
| Data Export | `cloudlens-cur` (CUR 2.0, hourly, resource IDs on, Parquet) | |

Ongoing cost is S3 storage only — a few cents a month at this account's spend.

## Remove it

```bash
ARN=$(aws bcm-data-exports list-exports --profile default --region us-east-1 \
      --query "Exports[?ExportName=='cloudlens-cur'].ExportArn" --output text)

aws bcm-data-exports delete-export --export-arn "$ARN" \
  --profile default --region us-east-1

aws s3 rm s3://cloudlens-cur-ACCOUNT_ID/ --recursive --profile default
aws s3api delete-bucket --bucket cloudlens-cur-ACCOUNT_ID --profile default
```

Deleting the export stops new files. Deleting the bucket removes the data
already written. Neither touches anything else.

## Unrelated, but worth doing

Check whether the profile you used authenticates as **root**
(`aws sts get-caller-identity` returning `iam::ACCOUNT_ID:root`).
AWS's own guidance is to delete root access keys and use an IAM user or role
instead — root keys cannot be scoped, cannot be limited by permission boundary,
and cannot be revoked without disabling them entirely.
