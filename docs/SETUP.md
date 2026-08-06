# Getting real data in

The tool reads two things: your AWS bill, and your code. Neither leaves your
machine.

This page covers switching on the bill export and granting the smallest useful
amount of access. It takes about ten minutes of work; if AWS has to generate
the export for the first time, the file itself appears within 24 hours.

---

## 0. Check whether it's already on

Many accounts have this enabled and forgotten.

**Console:** Billing and Cost Management → **Data Exports**

If an export already exists, note its S3 bucket and prefix and skip to step 2.

```bash
# Or from the CLI
aws bcm-data-exports list-exports
aws cur describe-report-definitions      # older-style reports
```

---

## 1. Create the export (once, ~5 minutes)

**Console:** Billing and Cost Management → Data Exports → **Create export**

| Setting | Value | Why |
|---|---|---|
| Export type | **Standard data export** | |
| Table | **CUR 2.0** | The current format. The legacy format also works. |
| Compression / format | **Parquet** | Much faster to read than CSV, and cheaper to store |
| Time granularity | **Hourly** | Daily works, but hourly is what makes idle detection meaningful |
| Include resource IDs | **Yes** | ← **Important.** Without this there is no per-resource attribution at all |
| Split cost allocation data | Yes, if you run EKS/ECS | Gives per-pod and per-task costs |
| S3 bucket | any bucket you control | |

**The one setting that matters most is resource IDs.** Without it the bill has
no resource-level detail, and attribution, most findings and every per-resource
saving become impossible. It is off by default.

Also worth doing while you're here: **Cost allocation tags → activate** any tags
you use for ownership. Tags only appear in the bill from their activation date,
though AWS now supports backfilling up to 12 months.

The first file lands within 24 hours, usually sooner. After that it refreshes
daily.

---

## 2. Grant read access

### Local runs (simplest)

Nothing to grant. The tool uses whatever AWS credentials are already in your
environment and reads the export directly.

```bash
cloudlens scan --cur s3://your-bucket/your-prefix/
```

### Multi-account, CI, or someone else's account

Deploy the least-privilege role in [`iam-readonly-role.json`](iam-readonly-role.json).
It is deliberately narrow enough to read in full:

- `s3:GetObject` and `s3:ListBucket`, **scoped to the billing bucket only**
- `ce:GetCostAndUsage` for the degraded fallback when no export exists
- `cloudtrail:LookupEvents` for ownership of recently-created resources
- Nothing else. No write actions of any kind.

Replace the two placeholders and create it:

```bash
sed -e 's/BILLING_BUCKET/your-bucket/g' \
    -e 's/TRUSTED_PRINCIPAL/arn:aws:iam::111122223333:role\/your-ci-role/' \
    docs/iam-readonly-role.json > /tmp/policy.json

aws iam create-role --role-name cloudlens-readonly \
  --assume-role-policy-document file:///tmp/trust.json
```

**Why a role rather than access keys.** Practitioners are direct about this:
fine-grained assumable roles are the professional expectation and long-lived
keys are the amateur signal. The objection people raise is to *unrestricted*
`sts:AssumeRole` with no resource or condition scoping — which is why this
policy names the exact bucket and grants no write actions. Read it before you
create it; it is short on purpose.

---

## 3. Run it

```bash
# Rates and reconciliation
cloudlens scan --cur s3://your-bucket/prefix/ --invoices invoices.json

# Everything: findings, ownership, AI defects, fixes
cloudlens report --cur s3://your-bucket/prefix/ --repo . --out report.xlsx
```

`invoices.json` is what makes the reconciliation gate work — the actual totals
from your bill:

```json
{ "2026-06": 48213.44, "2026-07": 51002.19 }
```

Find them in Billing → **Bills**, or:

```bash
aws ce get-cost-and-usage \
  --time-period Start=2026-06-01,End=2026-08-01 \
  --granularity MONTHLY --metrics NetUnblendedCost
```

Without it the tool runs, but says so plainly: nothing has been verified against
a real bill, and every figure is marked provisional.

---

## What runs where

| | Where it happens |
|---|---|
| Reading the bill | Your machine, streamed from your S3 bucket |
| Reading your code | Your machine, local disk |
| All analysis | Your machine, in memory |
| Anything sent to us | **Nothing.** There is no server and no account. |

The only file the tool writes outside its own output is when you run
`cloudlens fix --write`, which edits your local working copy so you can review
it with `git diff`. It never calls a mutating AWS API.

---

## Optional extras

**VPC flow logs** — unlocks network and edge costs, the single biggest cause of
surprise bills. Two caveats worth knowing before you enable them:

1. The fields that make edge costing possible — `pkt-dst-aws-service` and
   `flow-direction` — are **not** in the default format. Choose a custom format
   including them, or the tool will tell you it cannot compute edge costs.
2. Flow logs cost money and can be voluminous. We will not enable them for you,
   and if you already have them, point at them with `--flow-logs`.

**CloudTrail** — event history is always on and free, but covers only the last
90 days, so it helps with recently-created resources and not with the old
forgotten ones. That is why ownership is resolved from code first.

---

## If you can't enable the export

The tool still runs against Cost Explorer, which needs no setup:

```bash
cloudlens scan --cost-explorer
```

Be clear about what that costs you. Cost Explorer returns aggregates rather than
line items, so there are no per-resource savings, no reconciliation, and rates
fall back to public pricing — which is wrong for any account with a negotiated
discount, typically by 20-40%. The report labels the whole run accordingly, and
"enable the data export" becomes finding number one.
