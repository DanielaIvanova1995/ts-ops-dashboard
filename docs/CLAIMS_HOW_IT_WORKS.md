# Claims & Returns — how it works

A quick guide to the Claims section in TradeHub: what the system handles for you, and what still
needs a person. The one-line rule:

> **TradeHub does the logging, tracking, drafting, matching and flagging.
> You do the deciding, sending, and anything that moves money.**

Anything that leaves the building or can't be undone stays with a person, on purpose.

Below, ⚙️ = the system does it automatically · 👤 = someone has to do it.

---

## 1. A claim or return comes in

- ⚙️ Reads the **Meg - After Sales** and **Meg - Returns** mailboxes, works out what each email is
  (missing / wrong / damaged / faulty / not as described / return), and **creates the record**.
- ⚙️ **Shows it on Monday** — moves the order into the Aftersales group and sets the AfterSales
  label (claims) or Customer Stage label (returns).
- ⚙️ For returns: applies the **14-day window check** and pre-fills the **restocking fee** from the
  supplier's terms.
- ⚙️ **Drafts** the customer reply and the supplier claim email.
- 👤 **Read and send those drafts.** The system never sends email — every message is yours to check
  and send. Drafts never promise a replacement date, refund or goodwill; that's your call.

## 2. Working the case

- ⚙️ Change the **AfterSales / Customer Stage** label on Monday and it flows straight back into the
  claim's stage in TradeHub (and the other way — editing in the Claims page updates Monday).
- ⚙️ **Tracks the clock**: days since the customer last heard from us, days waiting on a supplier,
  whether a decision is overdue.
- 👤 **Make the decision** — replace / part-replace / refund / part-refund / credit only / goodwill /
  reject. The system records it; it doesn't decide it.
- 👤 **Chase the supplier and reply to the customer** (send the drafts). TradeHub flags when a case
  has gone quiet — you do the chasing.

## 3. The daily picture

- ⚙️ The **Claims dashboard** shows, live: today's decisions, cases that have gone quiet, the pipeline
  by stage, money owed back, the credit-review queue, and anything that failed to sync — plus a
  one-line **digest** ("Open X · decisions Y · gone quiet Z…").
- ⚙️ Each morning an alert sweep runs. Once switched on, it will **auto-flag stale claims as
  "Delayed Resolution"** and **post Natasha the listing-fix nudges** — but it still never emails
  anyone.
- 👤 **Act on what the dashboard surfaces.** It tells you what needs attention; you attend to it.

## 4. Credit notes (closing the money loop)

- ⚙️ When a supplier credit note comes through the invoice pipeline, TradeHub tries to **match it to
  the right claim** automatically (one open claim, amount within £1 → linked) and updates the net
  cost of the case.
- 👤 If it's unclear (several possible claims, or an odd amount) it lands in the **credit-review
  queue** — you click to **link or dismiss** it.
- 👤 The **vendor credit itself is still done by hand in QuickBooks.** Approving a credit note here
  only sets the Monday label; it never creates the QB credit.

## 5. Refunds & returns completion

- ⚙️ **Works out the net cost** (refund + extra cost − credit received) and tracks returns through to
  refund-due.
- 👤 **Process the refund in Shopify** and **book the collection** for returns. TradeHub tracks that
  it needs doing; the money and the physical collection are yours.

---

## What the system will NEVER do on its own

- Send any email (customer or supplier) — always a draft for you to send.
- Promise a refund, replacement, goodwill or compensation to a customer.
- Move money: no Shopify refunds, no QuickBooks vendor credits.
- Decide a resolution, a 48-hour exception, or an out-of-14-days return.

If something feels like it should have happened automatically and didn't, check the dashboard's
**Not synced** view first — that's where a failed Monday write shows up.
