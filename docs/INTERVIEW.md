# Interview notes

## In 30 seconds

Small shops can look healthy and still run out of cash, because rent, salaries and suppliers all land
in the same week. Liquidity Agent forecasts 14 days of cash, finds what causes a shortfall and proposes
a fix. The owner approves it, and only then does anything happen. If a supplier says no or a customer
pays late, it plans again, up to three times. Normal code does all the money maths. The LLM can choose
and explain a plan but cannot calculate, approve or act. It passes 29 of 30 test scenarios whose answers
were worked out by a separate program, with either a rule or Google Gemini choosing.

## Demo in two minutes

1. **Overview:** ₹88,000 today, ₹8,000 on 7 November, reserve ₹25,000.
2. **Check my cash**, then open the plans. Point out that nothing has run yet.
3. **Approve** the Balaji delay. The forecast is checked again and shows ₹34,000.
4. **Two customers pay late.** The case reopens.
5. **Approve the Venkat split.** Venkat refuses, nothing changes, and it is not offered again.
6. **Approve the Green Meadows chase.** They promise. The case stays open, because a promise is not cash.
7. **Green Meadows pays up.** Now it is marked as fixed.
8. **Audit trail**, then **Scenario results**, including the failure.

## Questions to expect

**Why double entry for such a small app?**
Every rupee has a source and a destination, so a bug shows up as books that do not balance. The
database itself refuses an unbalanced transaction, an edit to history, or cash below zero, even if the
Python code is wrong. Amounts are whole paise, because floats cannot hold 0.1 exactly.

**How do you stop a payment happening twice?**
The client sends an idempotency key. The key, a hash of the request, the money movement and the saved
response commit in one transaction. A retry finds the key and gets the saved response. The same key with
different content is an error. If the process dies before the commit, nothing happened, so a retry is
safe. A second guard sits on the bill: it can only be settled once, whatever the key.

**What if two requests arrive at the same moment?**
SQLite allows one writer. I take the write lock at the start of the transaction (`BEGIN IMMEDIATE`), so
the second request waits and then sees the first one's key.

**What exactly does the approval gate check?**
Just before each step: the run is in the acting state, there is an approval for this exact plan, the
steps match what was approved, earlier steps succeeded, the approval is under 30 minutes old, no number
behind the forecast has changed, and the owner's rules still hold. Any failure means nothing runs and
the refusal is logged.

**Why not let the LLM do more?**
It would make the parts that must be right unpredictable. So it reads through tools, picks from plans
the engine has already checked, and writes the explanation. A made-up plan or rupee amount is rejected.
If it fails twice, a rule takes over.

**Did the LLM do better than the rule?**
No. Both pass 29 of 30, and picking plans at random passes 28.2 on average. I ran that baseline because
the equal scores looked suspicious. The engine only offers plans that work, so the choice hardly affects
the outcome. That is the point of the design: safety does not depend on the model. What the model adds is
the explanation and the messages, and I have not measured their quality.

**What about prompt injection, say in a supplier's name?**
The worst it can do is make the model pick a different valid plan or write an odd message, and the owner
sees both before approving. It has no tool that pays, approves or changes a rule.

**What if it crashes halfway through an action?**
The step is marked as running before anyone is asked, and the request carries a key built from the run
and step. After a restart the same key gets the same answer. If the supplier had already agreed, that is
recorded even if the approval has expired since.

**How do you know the test score means anything?**
The answers come from a brute-force program that shares no code with the agent, and the scenarios were
committed before the first scored run. I also broke the agent on purpose to confirm the scorer notices.

**Which scenario fails, and why?**
Number 16. It needs three changes at once and plans are limited to two, to keep the owner's decision
simple. The agent hands over instead. I left the limit and the scenario alone, because changing either
just to pass would make the number worthless.

**What would you change for real use?**
Postgres and proper user accounts, a real bank feed, a forecast that learns weekly patterns instead of
assuming flat sales, and a trial with real shops. The current scores say nothing about real accuracy.

## Bugs worth telling

- **"Database is locked" on first start.** When several processes created the same database, 115 of 900
  opens failed. SQLite ignores its busy timeout while switching to write-ahead logging. A short retry
  around that one step brought it to 0 of 900.
- **An agreement that could vanish.** If the app crashed right after a supplier agreed, and the approval
  expired before the restart, the gate would have refused to record it. Now it first asks whether an
  answer already exists.

- **A live demo that seemed broken.** After deploying, my own browser check timed out on the first visit.
  The server was healthy, but the dashboard was loading the Claude SDK it never uses, on a very small CPU.
  I moved that code into its own module and added a test that keeps it out.

## Say it straight

- The 29 of 30 is on **synthetic** shops, for the rule and for Gemini. It is one Gemini run.
- It does not show that Gemini chooses well: random choices score 28.2.
- The live dashboard uses the rule, not an LLM.
- The Claude integration is built and tested against a fake server. It has not been scored live.
- Suppliers, customers and the bank are simulated.
