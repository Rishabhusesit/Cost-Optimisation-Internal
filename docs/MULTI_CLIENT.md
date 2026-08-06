# Running reviews for multiple clients

Three access tiers, chosen per client by what they already have rather than by
what we would prefer. All three are read-only, and all three can run in
parallel across a portfolio.

---

## The three tiers

| Tier | Client already has | Setup | What you get |
|---|---|---|---|
| **A — full** | Billing export enabled | None. Point at the bucket | Real negotiated rates, reconciliation to invoice, per-resource findings, usage-shape analysis |
| **B — export needed** | Nothing | Client deploys one stack, ~5 min, first file within 24h | Same as A, one day later |
| **C — instant** | Nothing, and won't wait | None | Trends, movers, spikes, commitment posture — but **list pricing**, no reconciliation, no per-resource savings |

Tier C is not a lesser version of the same report; it is a different and weaker
claim, and it says so on every page. Use it to start a conversation, not to
quote a number.

**Start every engagement by checking which tier applies.** Many accounts already
have the export enabled and forgotten, which turns a tier B client into tier A
with no work at all:

```bash
aws bcm-data-exports list-exports --profile client
aws cur describe-report-definitions --profile client
```

---

## Access: read-only and self-expiring

Give the client [`onboarding-stack.yaml`](onboarding-stack.yaml). It creates one
IAM role and nothing else.

```bash
aws cloudformation create-stack \
  --stack-name cloudlens-review \
  --template-body file://onboarding-stack.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameters \
    ParameterKey=ReviewerAccountId,ParameterValue=111122223333 \
    ParameterKey=ExternalId,ParameterValue="$(openssl rand -hex 24)" \
    ParameterKey=BillingBucketName,ParameterValue=their-billing-bucket \
    ParameterKey=AccessExpiresOn,ParameterValue=2026-09-30T00:00:00Z
```

Three properties are worth pointing out to the client explicitly, because they
are what makes this an easy yes:

**It expires on its own.** The trust policy carries a
`DateLessThan: aws:CurrentTime` condition. After that timestamp **AWS refuses
the AssumeRole call**. Access ending does not depend on us remembering to stop,
or on them remembering to revoke. Set it to the end of the engagement.

**It grants no write action at all.** The policy ends with a `Deny` on
`NotAction`, so anything not explicitly named is refused even if another policy
in the account would allow it. The whole permission set is five actions and
fits on one screen — read it to them.

**Revocation is one command.** `aws cloudformation delete-stack` removes the
role immediately, before expiry, no questions.

### Why a role and not access keys

Fine-grained assumable roles are the professional expectation; long-lived access
keys are the amateur signal, and a client's security team will read them that
way. The objection people raise in practice is to *unrestricted* `sts:AssumeRole`
with no resource or condition scoping — which is exactly why this one names the
bucket, requires an external ID, and expires.

**Use a different external ID per client.** Reusing one means a client who
learns it could, in principle, assume the role in another engagement.

---

## Ephemeral by construction

The design already avoids most of the data-handling problem, because there is
almost nothing to handle:

- The billing export is **read from the client's bucket, streamed into memory**.
  We do not copy it into our own storage, so there is no bucket of ours to
  secure, no retention policy to write, and no breach surface to explain.
- Analysis happens on the machine running the tool.
- The only durable artifact is the report you produce and hand over.

So "ephemeral" is enforced in three places rather than promised in one:

| Layer | Mechanism |
|---|---|
| Credentials | Session, capped by `MaxSessionDuration` (default 60 min) |
| Grant | Trust policy expires on a date AWS enforces |
| Data | Never copied; nothing to delete afterwards |

At the end of an engagement:

```bash
# Client revokes (or simply lets it expire)
aws cloudformation delete-stack --stack-name cloudlens-review

# You remove any local working copy
rm -rf ~/reviews/<client>
```

---

## Running a portfolio

Each client is a profile and a directory. Nothing is shared between them, and
no client's data is ever in the same process as another's.

```bash
for client in acme globex initech; do
  cloudlens report \
    --cur "s3://${client}-billing/exports/" \
    --invoices "clients/${client}/invoices.json" \
    --out "clients/${client}/report.xlsx"
done
```

For tier C clients, substitute `--cost-explorer`. The report labels itself.

**Keep `invoices.json` per client.** Without it the reconciliation gate cannot
run, and reconciliation is the one thing that separates this from every other
cost report the client has already ignored.

---

## What to tell a security reviewer

They will ask four questions. The answers are short:

> **What can it read?** The billing export in one named bucket, cost summaries,
> and CloudTrail event history. Optionally VPC flow logs, if you grant it.
>
> **What can it change?** Nothing. There is no write action in the policy, and
> an explicit `Deny` on everything unnamed.
>
> **Where does our data go?** Nowhere. It is read into memory on the reviewer's
> machine and analysed there. There is no service, no account, no upload.
>
> **How does access end?** On a date in the trust policy, enforced by AWS. Or
> immediately, by deleting the stack.
