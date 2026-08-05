# Code-Grounded FinOps — Design Spec v6

**Status:** v6, 2026-08-05 — validated against primary practitioner feedback
**Scope:** AWS + Kubernetes + data platform + AI/LLM spend
**Constraints:** free · low-friction · deterministic core · numbers that reconcile to the invoice

> **Why v5 existed.** v1–v4 all optimised *finding waste better*. That is the saturated part
> of the market and not where the failure is (§1). v5 repositioned around **the moment of
> decision**.
>
> **Why v6 exists.** A real r/aws thread — an engineer proposing almost exactly this product,
> with 34 comments of practitioner response — validated parts of the design, **falsified one
> of my claims about IAM**, and surfaced a capability I had no design for at all: **cost
> attribution and ownership discovery**, which was the single highest-upvoted request. See §2.

---

## 1. The finding that changes the strategy

**Cloud waste has not moved, despite the entire FinOps industry existing.**

| Evidence | |
|---|---|
| FinOps Foundation: 95,000+ members, 93 of the Fortune 100, 62,000+ trained practitioners | Adoption is not the problem |
| Waste stuck at **27–35%** for five years | Nothing is working |
| Absolute waste **tripled**: ~$120B (2021) → **$195–360B** (2025–26) | It is getting worse, not better |
| **40% of practitioners** say their top challenge is *getting engineers to act on recommendations* | The bottleneck is named |
| 89% say visibility affects daily work — yet **57% cannot track unit-level costs** | Dashboards ≠ outcomes |

Diagnosis, in the words of the practitioners: *"The failure point isn't the analysis — it's
the implementation gap."* And: *"the dashboards aren't reaching the people who make
provisioning decisions: engineers."*

HN practitioners are blunter still — *"there are dozens upon dozens of companies doing
exactly this sort of service,"* and *"engineering managers either don't understand or don't
care about cloud spend"* with no incentive to cut budgets mid-year.

**So: a better detector is a better product in a category that demonstrably does not work.**

### What actually correlates with 20–30% waste reduction

1. **Engineers own cost directly**, with visibility inside their workflow — not a monthly
   finance report
2. **Cost is a design constraint** — enforced in architecture review and **CI/CD gates**,
   before deployment
3. **Outcomes are measured**, not adoption — waste %, unit economics, implementation rate

Two independent builders have converged on this. Infracost pivoted to **Cost.dev** — cost
awareness inside the IDE and the coding agent. And an indie builder's post ("Why FinOps Tools
Fail") lands on: risk score, rollback procedure, Terraform diff, staged rollout — *"people
want AI to increase their confidence in decision-making, not replace human judgment."*

---

## 2. Primary practitioner evidence (r/aws thread)

An engineer posted almost exactly this product idea — *"an AI agent that reduces AWS costs
automatically… reads logs, predicts usage, and takes action"* — and got 34 comments. This is
the highest-value input we have, because it is the market reacting to our own concept.

### 2.1 Validated

| Practitioner said | Design implication |
|---|---|
| *"An agent that makes recommendations and answers questions would be fine, **especially if you could cross reference with say source repos**, but I'd be hesitant/against letting it make any decisions"* | **Two independent commenters asked for the code join, unprompted** — and both framed it as a *trust* mechanism, not a savings mechanism. Strongest possible validation of pillar C. |
| *"Recommendations plus clear reasoning is the safer path. If the agent can justify each change and **cross-check against repos or IaC**, it builds trust without risking blind automation."* | Same. Evidence + reasoning is the product, not automation. |
| *"Analyse EC2 logs for actual usage… as well as network activity via **VPC flow logs** and CW network metrics. Large estates tend to have unused servers."* | Confirms the edge/flow-log work (§9) and deeper-than-CPU idle detection. |
| *"Decommissioning servers stopped for a very long time… **and you don't need AI for this**"* | The core must be **deterministic**. The LLM is for explanation and narrative, never for arithmetic or detection. |
| *"If you can show '**agent saved $X this month**,' the product sells itself"* | The savings ledger is the commercial artifact, not a nice-to-have. |
| *"A chatbot that answers stakeholders' financial questions **with a damn Excel**"* | XLSX is a first-class output, not an afterthought. |
| *"Guardrails — don't auto-kill things without review. A mode where it suggests + I approve"* | Suggest-and-approve is the default and possibly the only mode. |

### 2.2 Falsified — a correction to v5

I claimed "no IAM role to grant" was a selling point. A practitioner corrected this directly:

> *"**Always IAM Roles.** There are very little use cases left for keys, which involves running
> the tool from users' workstations mainly. Either if you run as SaaS or within the customer's
> accounts, you always deploy **fine-grained assumable roles** in the AWS accounts you want to
> analyse."*

I had conflated two different things. The HN objection was to **unrestricted** `sts:AssumeRole`
with no resource or condition constraints — *not* to roles as such. Fine-grained least-privilege
assumable roles are the **professional expectation**, and access keys are the amateur signal.

**Corrected position (§10):** ship *both*. Workstation mode using existing credentials for the
zero-friction first run, and a published, auditable, least-privilege **read-only role** with
explicit resource and condition constraints for multi-account and CI use. The role is a trust
*asset* when it is tight and legible — not a liability.

### 2.3 The hardest objection, recorded honestly

> *"Automated optimization has been in market for **over a decade and nobody has managed to
> create a large business** doing it. AWS customers with enough spend aren't going to allow a
> 3rd party to manage their infrastructure… change control policies… the risk of a small 3rd
> party messing up is too high. You don't really have a strong value proposition — it's not
> difficult to use serverless RDS, EKS/ASGs and set your own tiering policies. Your **costs for
> ingesting and processing this data are going to be high** for even modest customers. This
> isn't a business."*

Four distinct claims, each of which the design must answer or concede:

1. **"Nobody built a large business here."** Largely true, and consistent with §1 — the
   industry's failure is structural (implementation gap), not a lack of detectors. We do not
   get to wave this away; it is why v5/v6 stopped competing on detection.
2. **"They won't let a third party act."** Conceded entirely. We do not act. Suggest-and-approve,
   read-only, diffs the customer merges themselves.
3. **"The easy wins are self-serve."** True — which is exactly why lifecycle checks alone are
   not a product, and why the differentiator must be rates + code + attribution.
4. **"Data ingestion costs will be high."** The sharpest technical objection, and one v5
   underweighted. **Our architecture is the answer:** CUR and flow logs are read into DuckDB
   **on the user's own machine**. No ingestion pipeline, no egress, no warehouse to fund, no
   per-seat data platform. This must be stated explicitly as a design property — it is a
   direct rebuttal, not an accident.

A second commenter put the same point as a question worth keeping on the wall:

> *"The irony is calculating the ROI for this agent… **Will it pay for itself? Will
> recommendations even get implemented?**"*

### 2.4 What I had no design for — and it was the top-voted ask

The most-upvoted comment in the thread was not about optimization at all:

> *"Please build an AI agent that will do **automatic cost allocation tagging**…"*

and, expanded:

> *"If it can have a large context and understand deeply who is doing what, then **scan the
> CloudTrail — see the event of provisioning a new resource without proper settings → chat to
> the owner in Slack/Teams → ask what is that? Collect the info and do some actions (at least
> tagging), then provide the report (e.g. hey you provisioned this and this, and you will pay
> that amount)**. For sandbox/dev/lab accounts where many people are free to do whatever they
> want, this will let you see the expenses without consuming cloudops time."*

This is a **complete product**, described by the customer, that I had not designed at all. See
§3.

---

## 3. ★ Attribution & ownership — the proposed v1 wedge

**The case for making this the wedge rather than optimization:**

| Test | Optimization | Attribution |
|---|---|---|
| Market saturation | *"dozens upon dozens of companies"* | Thin — mostly bolt-on tagging rules |
| Blast radius of being wrong | An outage | A wrong tag |
| Requires trusting an agent to act | Yes — the fatal objection | No |
| Requires change-control approval | Yes | Rarely |
| Addresses the #1 stated obstacle | Partly | **Directly** — 77% say visibility, 57% can't track unit costs |
| Precondition for everything else | — | **Yes.** Nobody acts on waste they don't own. |

Optimization runs straight into *"we won't let a third party touch our infrastructure."*
**Attribution does not.** And attribution is the precondition for the implementation gap
closing at all — an unowned finding has nobody to implement it.

### 3.1 CloudTrail is not the foundation — and must not be

**Facts, verified:**

- CloudTrail **Event history** is always-on and free in every account and region — *but it is
  90 days only, management events only*, and `LookupEvents` is throttled to **2 requests/sec
  per account per region, 50 results per page**.
- A **trail** (durable to S3, longer retention, data events) is opt-in. Many accounts have none.
- AWS Config gives `ResourceCreationTime` and a full resource timeline — but it is also opt-in
  and metered.

So "we don't have CloudTrail" usually means "no trail" rather than "no history." But the
sharper problem is this:

> **CloudTrail's 90-day window fails precisely where attribution matters most.** The resources
> most likely to be unowned are the ones nobody has touched in years — and those are exactly
> the ones whose creation event expired long ago.

A CloudTrail-first design would therefore be strongest where it is least needed. That is a
structural flaw, not a configuration gap. The answer is a **provenance ladder** in which
CloudTrail is one rung near the bottom — used opportunistically, never depended on.

### 3.2 The provenance ladder

Each rung is independent. We walk down until we have an owner with acceptable confidence, and
we always record which rung produced the answer.

| # | Source | Gives | Cost | Durable? |
|---|---|---|---|---|
| 1 | **IaC declaration** — TF state / CFN stack → repo → file:line → `git blame` → commit author → CODEOWNERS | Team, service, intent | Free | **Years** |
| 2 | **CloudFormation stack metadata** — `describe-stacks` / `describe-stack-resources` | Owning stack + creation time | Free | Stack lifetime |
| 3 | **AWS-generated tags** — `aws:cloudformation:stack-name`, `aws:autoscaling:groupName`, `eks:cluster-name`, `eks:nodegroup-name`, `kubernetes.io/cluster/*`, `elasticbeanstalk:environment-name`, `aws:sagemaker:*` | Owning construct | Free | Life of resource |
| 4 | **Attached IAM role / instance profile** — an instance running `payments-api-role`; a Lambda with `orders-svc-execution-role` | Very strong team signal | Free | Life of resource |
| 5 | **Network placement** — VPC / subnet / security-group membership and their names | Environment, often team | Free | Life of resource |
| 6 | **Creation timestamp** — `LaunchTime`, `CreateTime`, `InstanceCreateTime`, `CreationDate`, `StartTime` (present on nearly every describe API) | *When*, not who — but enables correlation with git history around that date | Free | Life of resource |
| 7 | **AWS Config** resource timeline | Creation time, change history, relationships | Metered, opt-in | Since enabled |
| 8 | **CloudTrail Event history** | *Who* ran the create call, from which principal | Free | **90 days only** |
| 9 | **CloudTrail trail / Config in S3** | Full history | Opt-in, metered | Since enabled |
| 10 | **Ask a human** in Slack/Teams | Ground truth | Their time | Permanent once recorded |

**Rung 1 beats rung 8 on every axis that matters.** Git history goes back years; CloudTrail
event history expires in 90 days. This is the strongest argument yet for the code join — it is
not merely a nicer source of ownership, it is the *only durable* one.

**Rungs 3–6 are free, universal, and require nothing to be enabled.** Even a totally untagged,
click-ops, CloudTrail-less account yields: what construct made this, what role it runs as, what
network it sits in, and how old it is. That is usually enough to name a *candidate* team and
ask one precise question.

### 3.3 Where CloudTrail genuinely does help

The 90-day window is a poor fit for archaeology but an excellent fit for the use case the
thread actually described — **sandbox, dev and lab accounts where people provision freely**.
There, the interesting resources are *new*, and event history covers them completely and for
free.

So: use CloudTrail for **recent, unattributed resources only** — which also neatly sidesteps
the 2 TPS throttle, because we never bulk-scan. We query it for the small set that failed rungs
1–6 *and* were created inside 90 days.

### 3.4 Degradation is explicit, and gaps become findings

Following the same rule as CUR access (§16): never degrade silently.

The report states attribution coverage per rung — *"68% from IaC, 9% from AWS-generated tags,
6% from IAM role, 4% from CloudTrail, 13% unattributed"* — so the reader knows exactly how much
weight each number carries.

And the absent capabilities become recommendations in their own right:

- *"No CloudTrail trail configured. Event history expires in 90 days; 312 resources predate it
  and can no longer be attributed to a creator by any AWS source. Creating a trail costs
  ~$X/month and makes this answerable from now on."*
- *"AWS Config not recording in 4 of 7 regions."*
- *"Cost allocation tags not activated — 12-month backfill available (§6)."*

That is honest, useful on the first run, and it converts our own blind spots into value.

### 3.5 When we ask a human

Only after rungs 1–9. The question is answerable in one line, with everything we *did* infer
already filled in:

> *"`i-0abc` — created 14 March 2023, in `subnet-prod-b`, running as `deploy-role`, member of
> ASG `legacy-batch`. No code reference found. $412/month. Which team owns this, and can it be
> retired?"*

Tags are optional, retroactive-only for 12 months, and chronically wrong — *"stale tags are
worse than missing tags."* The ladder is neither optional nor retroactive.

### 3.6 Why the Slack loop is the right shape

Every commenter who objected to autonomy accepted human-in-the-loop. This design is
*structurally* human-in-the-loop: the tool never decides ownership, it **asks the person who
already knows** and records the answer. Low risk, high trust, and it produces the artifact
FinOps says it lacks.

Note the counter-argument, also from the thread: *"Why not incorporate tagging when you
provision resources? That's the recommended approach."* Correct — and the reply is the honest
one: *"that's fine if you can enforce it across every team. In the real world that is not
always the case."* So we do both: the retrospective loop above, **and** a PR-time check that
new resources declare an owner before merge (§2 strategy, cost gate).

### 3.7 Output

A **cost allocation report** — coverage %, unallocated pool, per-team spend with confidence,
and the specific unanswered questions blocking full attribution. In XLSX, because that is what
was asked for.

---

## 4. Revised strategy

> **Intervene at the moment of decision. Use the report to get in the door.**

Three moments where cost is decided, and who is there today:

| Moment | Who's there | What's missing |
|---|---|---|
| **Writing code** (IDE / coding agent) | Cost.dev, Infracost | List price only; blind to what's already running |
| **Pull request** (cost gate) | Infracost + OPA | List price only; no runtime truth; no negotiated rates |
| **Running system** (the scan) | Everyone — saturated | Findings that never get implemented |

**Nobody connects them.** Infracost knows the list price of infrastructure that doesn't exist
yet. Cost platforms know the actual spend of infrastructure that does. **Neither knows both**,
and neither knows the negotiated rate.

Infracost's own users named the gap on HN: it *"estimates only infrastructure costs, not
runtime or consumption-based expenses"*; they asked for **committed-use-discount integration**
and for **runtime analytics and rightsizing from historical usage**. That request list is our
product spec, handed over by the incumbent's users.

### The PR comment nobody can write today

> **This change adds $312/month at your negotiated rate** (not list — from your CUR).
> Also: the last three resources you shipped from this module are still running and idle,
> costing **$1,840/month**. [see scan]
> Risk: low · Rollback: revert this commit · Blast radius: none outside `svc/orders`

That requires *simultaneously*: the effective rate card (§6), runtime state (§5), the code
join (§8), and delivery into the PR. No product has all four.

### Consequences for the roadmap

- The **free one-command scan** is the **entry point and adoption engine** — not the product.
  It is how we get into a repo. It must be excellent, but it is not the differentiator.
- The **PR/IDE integration** is the differentiator and the thing that moves the number.
- Every finding must ship with **risk score, rollback, blast radius, and a ready-to-merge
  diff** — the implementation gap is a *confidence* problem, not an information problem.
- We measure ourselves on **implementation rate and realised savings**, not findings count.

---

## 5. The cost surface has moved

Modern applications spend across three layers. Most tools only see the first.

| Layer | Waste evidence | AWS billing APIs? | Code-determined? |
|---|---|---|---|
| **1. Infrastructure** (EC2, RDS, S3, network, K8s) | K8s at 8% CPU / 20% memory; 83% of container spend idle | ✅ visible | Partly |
| **2. Data platform** (Snowflake, Databricks, BigQuery, Redshift) | **34% of Snowflake spend is idle warehouses** — >$1M/yr at scale; ~40% idle time | ❌ **completely blind** | ✅ heavily (SQL, warehouse config, dbt) |
| **3. AI / LLM** (Bedrock, tokens, RAG, agents, vector stores) | GPUs at 5% utilisation; 98% of practitioners now manage AI spend (31% in 2024); **50% of AI product companies don't track LLM cost at all** | ❌ nearly blind | ✅ **almost entirely** |

Layers 2 and 3 are where spend is growing, where the billing APIs cannot see, and where
**code determines cost**. That is our thesis, applied where it matters most.

Finout, Amnic and Datadog now unify all three — **as dashboards**, at list-ish rates, without
the code. That is the visibility-without-action failure mode again.

### Layer 3 is a pure code problem — and nobody covers it

AWS's own Prescriptive Guidance for agentic AI names the cost drivers precisely:

- LLM tier selection (premier model on low-risk requests)
- Prompt length and verbosity — *"token count is the biggest cost driver"*
- **Tool invocation sprawl** — redundant agent tool calls
- **Step Functions state explosion** — over-decomposed workflows
- **Unbounded event loops** and untuned retry/fallback chains
- RAG retrieval scope — unbounded knowledge-base context
- Missing tool-call caching

**Every one of those is a fact about a source file.** No billing API can see a missing
stopping condition, an uncapped prompt template, or a retry chain without a ceiling — and any
of them can produce a five-figure surprise. The RAG literature quantifies the upside: prompt
caching cuts input tokens up to **90%**, batch inference costs **50%** of on-demand, and model
tier choice alone can swing **~75%** per token.

The Agentic AI Lens (June 2026) formalises this: *reasoning cycles consume tokens through
iterative plan-execute-verify-reflect loops; multi-agent coordination adds multiplicative
overhead; autonomous tool invocations generate unpredictable cost spikes.*

**No cost tool on the market analyses any of this from code.** It is the clearest open field
we found.

---

## 6. Accuracy engine (unchanged, still foundational)

**No AWS API knows what you actually pay.** The Price List API is documented as *"for
informational purposes only"*; where it disagrees with the pricing page, AWS charges the
pricing page. Every tool pricing findings from it — including Infracost, and including the
reference repo studied — reports **list price to customers who don't pay list price** (20–40%
off is normal).

**Derive the real rate card** from the customer's own CUR:
`effective_rate = NetUnblendedCost / UsageAmount` per
`(service, usageType, region, instanceType, purchaseOption)`.

**One measure, consistently: net amortized.** Summing `lineItem/UnblendedCost` +
`savingsPlan/SavingsPlanEffectiveCost` double-counts every commitment-covered hour.

**The Reconciliation Gate:** if our total doesn't tie to the invoice, we publish the
discrepancy, not the numbers. FOCUS 1.2 added `InvoiceId` to make this possible.

**Counterfactual backtesting:** replay 90 days of real CUR with the change applied. *"Had this
been applied 1 May, your invoices would have been $5,940 / $6,310 / $6,180 lower."* A backtest,
not a forecast.

### Where AWS is blind

| Blind spot | Why | Our answer |
|---|---|---|
| Real price paid | Price List is list-only | Rate card from CUR |
| Memory & disk | CloudWatch collects **neither** from EC2 without the Agent | Detect agent; absent → no memory rightsizing. Bound from code (`-Xmx`, container limits, `shared_buffers`) |
| Resolution decay | 1-min kept 15d, 5-min to 63d, 1-hour beyond — a 90-day view is *already* hourly | Tiered read; state resolution per finding |
| Periodic jobs | Compute Optimizer's default lookback is 14 days; 3 months needs the **paid** enhanced metrics | Mine `CronJob` / EventBridge / GH Actions schedules from the repo |
| True snapshot size | `describe-snapshots` returns `VolumeSize` — the whole volume, not billed blocks | Billed GB-month from CUR. **Never treat `VolumeSize` as snapshot size** — inflates savings several-fold |
| Tags not retroactive | Only from activation; backfill limited to 12 months, 1 request/24h | Detect, report, hand over the backfill call; code join gives ownership without tags |
| Resource IDs optional | Some charges never emit them | Explicit unallocated pool with a reason, never a fabricated split |
| Inventory APIs partial | Config covers only supported types; Trusted Advisor's 482 checks need paid Support (56 free) | Union of Config + Resource Explorer + describes + **CUR-observed**. On the bill but in no inventory = a finding |
| Idle ≠ unneeded | Zero metrics can mean DR standby or quarterly batch | ≥3 independent signals + code join |

**Confidence tiers:** measured / derived / bounded. Never summed. Headline is a
confidence-weighted expected value with bounds.

---

## 7. Workload-aware rules (AWS Lens Catalog)

AWS publishes **17+ official Well-Architected Lenses** — Data Analytics, ML, Generative AI,
**Agentic AI**, Serverless, SaaS, Containers, DevOps, IoT, HPC, SAP, Financial Services,
Healthcare, Government — each with cost best practices carrying stable IDs (e.g. Data
Analytics `BP 11.1` decouple storage from compute, `BP 13.1` remove unused data and
infrastructure).

**But the AWS Well-Architected Tool is a self-assessment questionnaire.** A human answers from
memory; no evidence, no dollars, no verification. Partners auto-fill the *questionnaire*; none
compute the *dollars*.

**We evaluate it from evidence:** detect workload type from code → load matching Lens →
check each cost best practice against real infrastructure → pass/fail per BP ID, priced at the
effective rate.

> *"**BP 13.1 — FAIL.** Three Glue jobs untriggered in 94 days, no repo reference, $1,840/month
> at your effective rate. Evidence: [CUR lines], [CloudTrail], `pipelines/legacy_etl.tf:44`."*

Authoritative (AWS's own IDs), covers every application type, maintained free by AWS, and it
**requires the code join** — you can't tell a multi-tenant SaaS from a single-tenant app, or an
agent from a chatbot, without reading source. **Rules stored as YAML data, not code** — a new
lens is a new file; customers can add internal rules.

---

## 8. The code join

| Source | Method | Confidence |
|---|---|---|
| Terraform state | `terraform show -json` → address ↔ ARN | Exact |
| CloudFormation / CDK | `describe-stack-resources` → construct path | Exact |
| Terraform HCL | `python-hcl2` when state unavailable | High |
| K8s live objects | `last-applied-configuration`, Helm, ArgoCD labels | High |
| Tags | stack-name, service/repo tags | Medium |
| Naming | last resort, flagged inferred | Low |

**The residual is a feature** — resources resolving to nothing are click-ops or abandoned.
Headline metric: % of spend attributed to code (target >80% first run).

**Cost-to-commit attribution:** CUR and git are both time-series, so they join. *"This usage
type rose $2,100/month on 14 March; commit `a91f2` on 13 March changed the instance type in
`infra/orders/main.tf`."*

---

## 9. Edge costs

Every tool prices nodes; nobody free prices edges. Network is the #1 cause of surprise AWS
bills; cross-AZ is billed on **both** ends. VPC flow logs carry `traffic-path` (NAT / IGW /
TGW / peering / gateway endpoint), each priced differently — joined to topology and the rate
card, that yields per-edge dollars with a named fix.

*Honest scope: Vantage and Algomox sell versions of this. Our claim is narrower — free,
zero-setup, code-joined.*

---

## 10. UX & trust

```bash
npx cloudlens                 # scan → terminal summary        (entry point)
npx cloudlens --report        # full HTML + XLSX deliverable
npx cloudlens ci              # PR comment / cost gate          (the differentiator)
npx cloudlens fix arch-001    # ready-to-merge diff + rollback
```

**Trust is a hard requirement, not a feature — but "no role" was the wrong answer (§2.2).**

Two access modes, both read-only, both processing locally:

| Mode | For | Credentials |
|---|---|---|
| **Workstation** | First run, single account, zero friction | Whatever is already in the environment |
| **Role** | Multi-account, CI, scheduled | A published, auditable, **least-privilege read-only role** with explicit resource and condition constraints |

The HN complaint was about **unrestricted** `sts:AssumeRole` with no resource or condition
scoping — not about roles. A tight, legible, published role policy is a trust *asset*; access
keys are the amateur signal. We ship the role definition as reviewable code.

**Data never leaves the machine.** CUR and flow logs are read into a local DuckDB. No ingestion
pipeline, no egress, no warehouse to fund. This is the direct answer to *"your costs for
ingesting and processing this data are going to be high"* (§2.3) — a competitor running SaaS
ingestion pays that cost on every customer; we pay it on none.

**The core is deterministic.** Detection, pricing and reconciliation are arithmetic over the
CUR and the resource graph — no model in the loop. The LLM writes explanations and answers
questions. This answers *"you don't need AI for this"* (correct) and *"the irony is calculating
the ROI for this agent"* — there is no per-scan inference bill to justify.

| Competitor | Cost to even try |
|---|---|
| Cloud Custodian | Hand-written YAML, own servers, "needs a dedicated team" |
| Komiser | Run and maintain a server |
| Kubecost / OpenCost | Helm install into the live cluster |
| Infracost / Cost.dev | Easy — but list price, and blind to what's running |
| AWS WA Tool | A manual questionnaire |
| AWS FinOps Agent / Bedrock blueprints | Console/deploy, Cost Explorer only, conversational |

### 10.1 Distribution — one engine, several front doors

**The engine is a single local binary.** Everything else is a thin surface over it. This is not
an aesthetic choice — three of our core properties depend on it:

| Property | Why it needs local execution |
|---|---|
| Code join works | The engine runs **where the repo is**. A hosted service has no repo. |
| No third-party trust needed | Uses credentials already present; nothing to grant |
| Data cost is zero | CUR and flow logs never leave the machine (§2.3) |

| Front door | Command | Who it's for |
|---|---|---|
| **CLI** | `npx cloudlens` | First run. Zero friction, nothing to install |
| **MCP server** | `cloudlens mcp` | Coding agents (Claude Code, Cursor). **Best fit** — the agent is already in the repo, with credentials |
| **Skill / plugin** | thin wrapper | Methodology + report shape; ~30–50 tokens until invoked |
| **CI** | `cloudlens ci` | PR comments and cost gates, in *their* pipeline with *their* token |
| **Report file** | `--report` | The artifact that travels to finance. Self-contained HTML/XLSX — no login, no hosting |

**MCP tool surface:** `scan` · `explain <finding>` · `attribute <resource>` · `price <plan>` ·
`query <natural language>` (over the local DuckDB) · `fix <finding>`.

### 10.2 Why a credentials portal is the wrong first move

A hosted portal where the user pastes AWS details is the obvious shape, and it breaks three
things at once:

1. **It cannot see the code.** The entire differentiator (§8) requires the repo. A portal would
   need a *second*, harder permission grant — a GitHub App with source access — which is a
   far bigger ask than AWS read-only.
2. **It resurrects the trust objection.** Practitioners were explicit: *"customers with enough
   spend aren't going to allow a 3rd party to manage their infrastructure."* A portal makes us
   that third party on day one, before we have earned anything.
3. **It resurrects the cost objection.** *"Your costs for ingesting and processing this data are
   going to be high."* A SaaS pulls every customer's full CUR into its own infrastructure and
   pays for it forever. Local execution pays it never.

**The portal comes later — and never holds credentials.** When teams need a shared view, the
correct shape is: the customer's own CI runs the scan and **pushes a signed result bundle** to
the portal. The portal stores findings, tracks implementation rate and the savings ledger, and
renders dashboards. It never has AWS access, never has repo access, and cannot be a breach
vector for either. That preserves every property above while still giving the exec/finance view.

**One honest gap:** a FinOps or finance person with no repo and no CLI has no good door. Their
answer is the XLSX someone else generated, plus (later) the portal. We should not pretend the
first run is for them — the first run is for an engineer, and that is deliberate, because §1
says the engineer is the person who was never reached.

---

## 11. The report

Entry point, not the product — but it must stand next to a Big-4 deliverable.

Cover & scope · **executive summary** · **data quality & coverage (placed second — what we
could and couldn't see)** · reconciliation to invoice · spend baseline · allocation & unit
economics · **lens conformance by BP ID** · findings by waste class · commitment & rate
posture · network/edge costs · trend & anomalies with cost-to-commit · **action plan with
implementation rate tracking** · appendices including **every query run**.

Differentiators: data-quality section second not buried · reconciled to invoice · every number
traceable (blank with a reason beats a guess) · reproducible · backtested not projected ·
**FOCUS 1.2 JSON export**.

Formats: terminal · single-file HTML · XLSX · PDF · FOCUS JSON · Markdown for PR bodies.

---

## 12. Safety model

Five mandatory fields per finding: **evidence** (each traceable) · **confidence**
(measured/derived/bounded) · **blast radius** · **rollback** · **failure statement** in plain
English. Default to the safe classification under uncertainty.

This is not just safety — per the implementation-gap research, it is the *adoption* mechanism.
Teams don't act because they fear breaking things. Risk score + rollback + staged path is what
converts a finding into a merge.

---

## 13. The flow

### 13.1 Runtime pipeline

Six phases. Everything runs locally; nothing is uploaded.

```
┌─ 0 · PROBE ────────────────────────────────────── ~10s ─┐
│  credentials (workstation creds │ assumed role)         │
│  scope: accounts (Organizations) × regions              │
│  repo: git root, terraform/CDK, k8s manifests, helm     │
│  CAPABILITY MANIFEST — probe what exists:               │
│    CUR? trail? Config? flow logs? Storage Lens?         │
│    Compute Optimizer opted in? Support tier?            │
│    CloudWatch Agent coverage %?                         │
│  → determines the mode we run in and what we may claim  │
└─────────────────────────────────────────────────────────┘
┌─ 1 · INGEST (parallel, local) ──────────────── ~1–3min ─┐
│  CUR from S3 ──────────────────────► DuckDB             │
│  inventory union: Config ∪ Resource Explorer ∪          │
│                   describes ∪ CUR-observed              │
│  CloudWatch, tiered: 15d@1m · 63d@5m · 455d@1h          │
│  VPC flow logs (if on, sampled) ───► DuckDB             │
│  IaC: tfstate/plan · CFN stacks · k8s · helm            │
│  git: log · blame · CODEOWNERS                          │
└─────────────────────────────────────────────────────────┘
┌─ 2 · MODEL ──────────────────────────────────── ~20s ───┐
│  ① RATE CARD    NetUnblendedCost / UsageAmount          │
│                 per usage-type → real negotiated price  │
│  ② RECONCILE    Σ our lines ≟ invoice   ── FAIL ──┐     │
│                 pass → every $ is trustworthy     │     │
│  ③ GRAPH        nodes + EDGES (flow logs+topology)│     │
│  ④ CODE JOIN    resource → file:line → team       │     │
│  ⑤ PROVENANCE   10-rung ladder → owner + rung     │     │
│  ⑥ WORKLOAD     which WA Lenses apply             │     │
└───────────────────────────────────────────────────┼─────┘
                                                    │
   ┌────────────────────────────────────────────────┘
   ▼  reconciliation failed → report the discrepancy,
      mark all figures unverified, do NOT publish savings
┌─ 3 · ANALYZE (parallel) ─────────────────────── ~30s ───┐
│  attribution: coverage · unallocated pool · per team    │
│  lens conformance: pass/fail per BP ID                  │
│  waste classes 3–7 · AI/LLM code analyzers · edges      │
└─────────────────────────────────────────────────────────┘
┌─ 4 · PRICE & RANK ───────────────────────────── ~15s ───┐
│  price at effective rate  →  confidence tier            │
│  backtest top findings against 90d of real CUR          │
│  risk score · blast radius · rollback                   │
│  rank = (savings × confidence) ÷ risk                   │
└─────────────────────────────────────────────────────────┘
┌─ 5 · DELIVER ───────────────────────────────────────────┐
│  terminal · HTML · XLSX · PDF · FOCUS JSON              │
│  PR comment (in CI) · `fix` → diff + rollback           │
│  Slack questions for the still-unattributed             │
│  LEDGER: finding IDs → implementation → realised $      │
└─────────────────────────────────────────────────────────┘
```

**Two gates that no competitor has.** The reconciliation gate (phase 2②) stops us publishing
numbers that don't tie to the invoice. The capability manifest (phase 0) stops us claiming
coverage we don't have. Both fail *loudly* — silent degradation is the failure mode we are
built to avoid.

### 13.2 What the user actually experiences

| When | Action | Result |
|---|---|---|
| Day 0 | `npx cloudlens` | ~4 min. Terminal summary + HTML report. Nothing configured, nothing installed, nothing uploaded. |
| Day 0 | `--report` | XLSX to send to finance. Coverage stated per provenance rung. |
| Day 1 | Answer ~12 Slack questions | Attribution coverage jumps; answers persist as tags and rules |
| Week 1 | `cloudlens fix <id>` | A PR with the diff, the evidence, the rollback, the blast radius |
| Ongoing | `cloudlens ci` | Every PR gets its cost delta **at your negotiated rate**, plus idle resources from the same module |
| Monthly | `cloudlens ledger` | Implementation rate and **realised** savings against the actual bill |

### 13.3 Where this genuinely beats a human expert — and where it does not

| | Tool | Human expert |
|---|---|---|
| Coverage | Every resource, region, account | Samples |
| Consistency | Identical rules every run | Varies by reviewer and by day |
| Real rates | Derives the full rate card from CUR | Usually reaches for list price |
| Reconciliation | Every run ties to the invoice | Effectively never done by hand |
| Backtesting | Replays 90 days of CUR per finding | Infeasible manually |
| Code join at scale | 5,000 resources → file:line | One or two, by hand |
| Turnaround | Minutes | A two-week engagement |
| **Business context** | — | **Wins.** Is this product line being sunset? |
| **Negotiation with AWS** | — | **Wins.** |
| **Organisational politics** | — | **Wins.** |

The last three are exactly why the design is **suggest-and-approve**, never autonomous. The
goal is not to replace the judgement — it is to make sure the human exercising it has complete,
correctly-priced, evidence-backed options in front of them. That is a bar no manual review can
reach, and it is achievable.

---

## 14. Build plan

**Decision: attribution is the v1 wedge** (§3). Rationale: unsaturated; blast radius of being
wrong is a wrong tag rather than an outage; needs no change-control approval; addresses the #1
stated obstacle directly; and it is the precondition for anyone acting on waste at all.
Reversible — if week 5 shows attribution doesn't land, the accuracy engine and code join built
in weeks 1–3 serve optimization equally well.

| Weeks | Deliverable | Exit criteria |
|---|---|---|
| **1–2** | Capability probe · CUR → DuckDB · **effective rate card** · **reconciliation gate** | Computed total ties to a real invoice within tolerance |
| **2–3** | Inventory union · code join · **provenance ladder rungs 1–6** | >80% of spend attributed to code and/or owner, with rung breakdown |
| **3–4** | **★ Attribution report + XLSX** · coverage-per-rung · unallocated pool | Coverage lifted on a real account **without hand-tagging anything** |
| **4–5** | Slack/Teams ownership loop · CloudTrail rung 8 (recent only) · PR owner-tag gate | One human answer measurably moves coverage |
| **5–6** | Lens rule engine (YAML) · lifecycle analyzers · report v1 · CLI | One command end-to-end; findings priced and citing BP IDs |
| **6–7** | **PR integration** — rate-aware cost diff + idle-from-this-module callback | A PR comment no competitor can produce |
| **7–8** | **AI/LLM analyzers** — stopping conditions, prompt caps, tool sprawl, RAG scope, model tier, caching | Detect a missing stopping condition and price its loop cost |
| **8–9** | Edge/architecture analyzers (flow logs) · orphaned + idle (K8s, GPU, SageMaker) | A network finding proven in dollars; low false-positive rate |
| **9–10** | Intent analyzers · **`fix` command** (diff + rollback + risk score) | A real, merged PR |
| **10–11** | **Counterfactual backtesting** · savings ledger v1 | A finding proven against 90 days of real invoices |
| **11–12** | Data-platform layer (Snowflake/BigQuery idle + query waste) · FOCUS export | Idle-warehouse finding priced at real rates |
| **12+** | Ledger v2 (implementation rate) · multi-account · FinOpsBench | Published benchmark |

**Sequencing rules that are not negotiable:**

1. **Accuracy engine before any analyzer.** A finding priced at list price is worse than no
   finding — it destroys trust the first time someone checks the invoice.
2. **PR integration by week 7, not last.** Shipping detection without a delivery path into the
   engineer's workflow repeats the industry's documented failure (§1).
3. **Every analyzer ships with risk score + rollback + blast radius**, or it doesn't ship. The
   implementation gap is a confidence problem.

**Stack:** Python 3.12 · `boto3` · **DuckDB** (CUR + flow logs, local) · `python-hcl2` ·
`kubernetes` · `mcp` SDK. CUR from S3 into DuckDB — Cost Explorer bills **$0.01/request** and
is an aggregate view, not line-item truth.

**Rules as data.** Every lens best practice and every analyzer is a YAML rule (ID, lens,
detection query, evidence template, fix template, risk). New coverage = new file, no engine
change. Customers can add internal rules, mirroring AWS Custom Lenses.

**The metric we are judged on is implementation rate**, not findings count. If findings rise
and implementation stays flat, the product is failing regardless of how good the detection is.

---

## 15. Business model

**Free and open source, permanently** — scan, all lenses, all analyzers, report, PR comment.

Paid, later: continuous multi-account scanning · the **savings ledger** (implementation rate
and realised savings — the CFO artifact and the metric the industry says it lacks) · org RBAC,
audit trail, policy enforcement.

**FinOpsBench** — the industry admits there is no neutral benchmark. Synthetic account + repo
with planted findings across all waste classes and several workload types, scored on precision,
recall and dollar accuracy. Publish on Hugging Face; nothing exists there for this domain.

---

## 16. Risks

| Risk | Where we stand |
|---|---|
| **"Nobody has built a large business here in a decade"** | The single strongest objection we received (§2.3), and we concede the history. Our answer is that the graveyard is full of *detectors* and *autonomous optimizers*; we are neither. If attribution + rates + code + implementation-rate tracking also fails, the thesis is wrong and we should know within one design partner. |
| **The implementation gap may beat us too** | It has beaten an entire industry. Mitigation is structural: attribution first (nobody acts on unowned waste), then risk score + rollback + ready diff + PR-time delivery. Implementation rate is the headline metric — if it's low, the product is failing regardless of findings count. |
| **Data processing cost at customer scale** | Answered architecturally: local DuckDB, no ingestion pipeline, no egress (§10). Needs proving on a genuinely large CUR — a real week-1 test, not an assumption. |
| **Engineers may not care** | HN: managers *"don't understand or don't care."* Which is why we attach cost to *their* PR, in *their* workflow, in seconds — not a finance report. |
| **No CUR access** | Degrade explicitly to *list-price mode*, label the whole report, make "enable CUR" finding #1. Never fall back silently. |
| **Reconciliation gate too strict** | Credits, refunds, tax, marketplace charges make real CURs messy. Needs a tolerance band and per-charge-type delta breakdown. |
| **AWS is closing in** | COP202 added unused-NAT-Gateway detection; AWS publishes FinOps-agent blueprints as free tutorials. Chat-with-your-bill is already commodity. Stay in code, rates, and implementation. |
| **Cost.dev owns the IDE moment** | They're at list price with no runtime. We win on rates + runtime + code join, not on being first to the IDE. |
| **Layer 2/3 scope creep** | Three layers is a lot. Sequence it: infra and AI first (AI has zero competition), data platform at week 10+. |
| **Wrong recommendation → outage** | Read-only, confidence-gated, nothing auto-applied below high confidence. |

---

## 17. Open questions

- [ ] Product name
- [ ] Design partner: real AWS account **with CUR enabled** + matching IaC repo. Blocks week 1.
- [ ] Which lenses first? *Recommend:* Serverless, Data Analytics, GenAI/Agentic.
- [ ] Reconciliation tolerance before we refuse to publish?
- [ ] **Does the PR integration require a GitHub App?** That reintroduces the trust/permission
      problem HN flagged. *Recommend:* run in the customer's own CI with their token; never
      host a bot.

---

## Appendix — source material reviewed

AWS Well-Architected Lens Catalog (Data Analytics, GenAI, Agentic AI, ML, SaaS cost pillars) ·
AWS Prescriptive Guidance, agentic AI on serverless · AWS Price List API docs · CUR / FOCUS 1.2 ·
re:Invent 2025 COP202 · AWS Bedrock AgentCore FinOps agent blueprint & Bedrock Agents cost
Guidance · FinOps Foundation State of FinOps 2026 · CloudCostChefs FinOps adoption paradox ·
"Why FinOps Tools Fail" (indie builder) · Cast AI Kubernetes/GPU reports · Hacker News threads
(Infracost JetBrains plugin; AWS spend-reduction service) · Cost.dev / Infracost Dev ·
Revefi on AI agents for cost optimisation · RAG cost-optimisation analysis (prompt caching,
batch inference, semantic caching, model tiering) · Snowflake/Databricks/BigQuery waste data ·
LLM observability landscape (Langfuse, Helicone) · `awesome-aws-cost-optimization`,
`awesome-agentic-finops` · Invero FinOps Ready sample report · Cloud Custodian / Komiser /
Kubecost / Infracost docs.

**Primary source — r/aws thread** (*Building AI Agent for AWS Cost Optimization – Need
Feedback!*, 34 comments), supplied directly. Drove all of §2 and §3. Notably, the OP's own
project converged on a **Claude plugin** (`prajapatimehul/claude-aws-cost-saver`) rather than
an autonomous agent — the same conclusion the thread's objections push toward, and an
independent data point on where this idea lands when it meets reality.

**Revefi / RADEN** — vendor content, weighted as such. Confirms the data-platform layer
(Snowflake/Redshift/BigQuery/Databricks) is a funded, distinct market. Its build-vs-buy table
is self-serving and its 50–60% savings claims are unverifiable, which is itself the argument
for FinOpsBench and the reconciliation gate.

**Could not access:**
- **YouTube** (4 links) — transcripts not extractable. COP202 confirmed and incorporated via
  search; one link appears to be a Khan Academy calculus video.
- **Ask HN #31577243** — repeated HTTP 429.
