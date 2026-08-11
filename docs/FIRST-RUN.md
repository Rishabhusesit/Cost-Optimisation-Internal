# First run

Four commands, about five minutes, and nothing is changed in your AWS account.

## 1. Get `uv`

`uvx` fetches and runs the tool in a throwaway environment, so there is nothing
to clone and nothing left behind.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh     # macOS / Linux
```

Windows PowerShell: `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`

Already have Python and would rather not install `uv`? `pip install
cloudlens-mcp` works too, and gives you the same `cloudlens` command.

## 2. Point it at an AWS account

Whatever you already use for the AWS CLI is what it uses — no new credential,
nothing stored, nothing uploaded.

```bash
aws configure --profile myaccount        # access keys
aws sso login --profile myaccount        # or SSO
```

If `aws sts get-caller-identity --profile myaccount` prints an account number,
you are ready.

## 3. Check what that credential can see

```bash
uvx --from cloudlens-mcp cloudlens doctor --profile myaccount
```

Do not skip this. The tool degrades quietly: a permission it does not have
makes one check return nothing, which reads exactly like that check finding
nothing. `doctor` is the difference between a short report and a blind one.

It separates what is fatal from what merely costs you findings. Cost Explorer
is fatal — without the bill there is nothing to analyse. Missing `ecr:` access
just means container images go unexamined, and the report says so.

Nothing to grant? [iam-readonly-role.json](iam-readonly-role.json) is a policy
containing exactly the 18 read actions this uses and denying everything else.

## 4. Run it

```bash
uvx --from cloudlens-mcp cloudlens check --profile myaccount
```

```
About $483.28 a month.
$418.59 a month looks avoidable (48% of the bill).

$364.80/month — EKS cluster paying the extended-support penalty
  Why: Billing 24.0 penalty-hours a day over the last 9 days
  Do:  Upgrade the cluster to a version still in standard support.
  Risk if wrong: The charge is certain and the upgrade is not free.
```

Nothing has been changed. Every line is a suggestion with the evidence
attached and a statement of what breaks if it is wrong.

## Then: what it did not look at

```bash
uvx --from cloudlens-mcp cloudlens coverage --profile myaccount
```

A report with three findings reads identically whether it examined 95% of your
bill or 5%. This is the denominator — every dollar is flagged, checked and
clean, or never examined, with the unexamined ones listed largest first.

Read this before concluding an account is clean.

## Using it from an agent instead

```bash
uvx --from cloudlens-mcp cloudlens install
```

Installs the Claude skill and prints an MCP entry to paste into Cursor, Claude
Desktop or `.mcp.json`. Then ask in plain English: *"what's wasting money in my
AWS account?"*

## What it will not do

It has no write path. There is no mutating AWS call anywhere in the codebase,
`show_fix` returns a diff for you to review rather than applying it, and the
only file it ever writes goes into your own working copy.

It reads your bill locally and sends nothing anywhere.

## If the numbers look wrong

Tell us, and include the output of `cloudlens doctor` and `cloudlens coverage`.
Most surprises are one of three things: a permission that silently removed a
check, spend that no rule examines, or a month still in progress being compared
against finished ones. All three are visible in those two commands.
