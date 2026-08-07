---
name: cloudlens
description: Find avoidable AWS cost on an account, with evidence. Use when asked why a cloud bill is high, what is wasting money, whether resources are actually being used, what changed in a bill, or to check Free Tier allowances. Read-only — it cannot change anything in AWS.
---

# Finding avoidable AWS cost

Answer with evidence, and be as clear about what you could not check as about
what you found.

## Start here

```
what_is_wasting_money(profile="<aws-profile>")
```

No setup needed — it uses Cost Explorer. If the account has a billing export,
pass `cur="s3://bucket/prefix/"` as well: that adds per-resource detail,
ownership, and reconciliation against the real invoice.

## Then always ask what was missed

```
what_was_not_examined(profile="<aws-profile>")
```

**A short findings list means one of two very different things** — a clean
account, or a narrow ruleset. Only this distinguishes them. Report the
`never_examined` figure alongside any total, or the reader will assume the
first when it is often the second.

## Reading the results

Each finding carries four fields that matter more than the dollar figure:

- **`confidence`** — `measured` came from the bill or from CloudWatch.
  `derived` rests on a published ratio. `bounded` means the waste is real but
  its size is not known. Never add these together as if they were equal.
- **`risk`** — how much damage acting on it could do.
- **`blast_radius`** — what stops working.
- **`if_we_are_wrong`** — the case where this finding is a mistake. **Always
  relay this.** A dormant service and a disaster-recovery standby look
  identical from the outside, and the person reading knows which they have.

Findings with `monthly_saving: 0` in `headlines` are not trivial. They are
conclusions too large to attach to one line item — "nothing in this account is
being used" claims no figure precisely because it describes the same money as
everything beneath it.

## Suggesting a fix

```
show_fix(finding_id="<id>", repo="<path-to-terraform>")
```

Returns a unified diff or an AWS CLI command. **Nothing is applied.** Present
it for review; do not offer to run it, and do not run it yourself.

## Other tools

- `what_changed` — growth, the services driving it, spikes. Complete billing
  periods only; a month still running is not comparable to a finished one.
- `free_tier_status` — allowances and how close the account is. Usage just over
  an allowance is the cheapest saving there is, because the whole charge
  disappears when it drops back under.
- `capabilities` — what the server can and cannot do. Useful to quote when
  someone asks whether it is safe to grant.

## How to report

State the spend, then what looks avoidable, then what was never examined. Give
each finding its evidence and its failure case. If nothing was found, say so —
and say how much of the bill was actually checked.

Do not sum confidence tiers into one headline. Do not present a `bounded`
figure as if it were measured. Do not recommend deleting anything without
relaying `if_we_are_wrong`.
